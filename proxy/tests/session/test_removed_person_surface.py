"""A person with no place on an agent sees none of its chats, their own
included, and gets every one back when they are added again.

The one check is ``visibility.may_open_chat`` (a person whose role on the
chat's agent is ``roles.NO_ACCESS`` opens nothing there, an admin opens
everything); a reader that holds no chat asks ``visibility.holds_place``.
Nothing is deleted: the agent's history setting still ages the chats.

Run: cd proxy && venv/bin/pytest tests/session/test_removed_person_surface.py -v
"""

from __future__ import annotations

import ast
import asyncio
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from api.agents import chats as chats_api
from app import app
from auth import roles
from auth.providers import UserContext, create_session_jwt
from core.session import visibility
from storage import database as task_store
from storage.automation import notification_store
from storage.pg import get_conn
from tests._paths import PROXY_DIR, tracked_files

client = TestClient(app)

AGENT, OTHER = "agent-left", "agent-kept"
PERSON = "user-leaver"
CHAT, KEPT_CHAT = "chat-on-left", "chat-on-kept"


@pytest.fixture
def leaver(temp_db):
    from storage.agents import agent_store
    for slug in (AGENT, OTHER):
        agent_store.create_agent(slug, slug, collaborative=True, default_scope="user")
    task_store.upsert_user(PERSON, "leaver@test.com", "Lee Leaver", "member")
    for slug in (AGENT, OTHER):
        task_store.add_user_agent(PERSON, slug, roles.EDITOR, "test")
    task_store.create_chat(CHAT, PERSON, AGENT, "auto", title="zebra plan on the left agent")
    task_store.create_chat(KEPT_CHAT, PERSON, OTHER, "auto", title="zebra plan on the kept agent")
    for chat, slug in ((CHAT, AGENT), (KEPT_CHAT, OTHER)):
        notification_store.create_delivery(PERSON, f"Done on {slug}", "the answer", "info", "user",
                                           "task", agent_slug=slug, chat_id=chat)
    notification_store.create_delivery(PERSON, "No agent", "a platform notice", "info", "user",
                                       "platform")
    return PERSON


def _removed(on: bool) -> None:
    with get_conn() as conn:
        if on:
            conn.execute("DELETE FROM user_agents WHERE sub=%s AND agent=%s", (PERSON, AGENT))
        conn.commit()
    if not on:
        task_store.add_user_agent(PERSON, AGENT, roles.EDITOR, "test")


def _get(path: str, sub: str = PERSON):
    user = task_store.get_user(sub)
    cookie = create_session_jwt(user["sub"], user["email"], user["name"], user["role"])
    return client.get(path, headers={"Cookie": f"session={cookie}"})


def _person() -> UserContext:
    agents = task_store.get_user_agent_roles(PERSON)
    return UserContext(sub=PERSON, email="leaver@test.com", name="Lee", role="member",
                       agents=list(agents), agent_roles=agents)


def _what_the_person_sees() -> dict:
    listed = {c["id"] for c in _get("/v1/chats").json()["chats"]}
    return {
        "the agent's list": _get(f"/v1/chats?agent={AGENT}").status_code,
        "every agent's list": sorted(listed & {CHAT, KEPT_CHAT}),
        "the search": _get(f"/v1/chats/search?q=zebra&agent={AGENT}").status_code,
        "the chat by id": _get(f"/v1/chats/{CHAT}").status_code,
        "the inbox": sorted(d["title"] for d in _get("/v1/notifications").json()["deliveries"]),
        "the unread count": _get("/v1/notifications/unread-count").json()["count"],
        "an outside link": chats_api.sub_can_share_chat(PERSON, task_store.get_chat(CHAT)),
        "the Active-now widget": chats_api._widget_chat_visible(_person(), task_store.get_chat(CHAT)),
        "the place": visibility.holds_place(PERSON, AGENT),
    }


SEES_ALL = {
    "the agent's list": 200,
    "every agent's list": sorted([CHAT, KEPT_CHAT]),
    "the search": 200,
    "the chat by id": 200,
    "the inbox": ["Done on agent-kept", "Done on agent-left", "No agent"],
    "the unread count": 3,
    "an outside link": True,
    "the Active-now widget": True,
    "the place": True,
}


@pytest.fixture
def doors(leaver, monkeypatch, tmp_path):
    """The person's other doors to their chat: an API key that reaches the
    agent, a media link of the chat, and the voice door (its service is
    there)."""
    import config
    from api.duplex import duplex
    from auth import api_keys
    from services.infra import api_key_manager as akm
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    picture = tmp_path / AGENT / "workspace" / "plan.png"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"\x89PNG plan")
    task_store.create_media_token("tok-plan", str(picture), mime="image/png", media_kind="image",
                                  chat_id=CHAT, owner_sub=PERSON, agent=AGENT)
    monkeypatch.setattr(duplex.audio_service, "duplex_capability", lambda: {"available": True})
    api_keys.forget()
    akm.clear_keys_off_cache()
    _row, key = akm.create_user_key(user_sub=PERSON, name="walk", permissions=["chat"],
                                    agents=[AGENT], expires_in_days=7)
    yield key
    api_keys.forget()


def _cookie_call(method: str, path: str, **kw):
    user = task_store.get_user(PERSON)
    cookie = create_session_jwt(user["sub"], user["email"], user["name"], user["role"])
    return client.request(method, path, headers={"Cookie": f"session={cookie}"}, **kw)


def _what_the_doors_answer(key: str) -> dict:
    by_key = {"Authorization": f"Bearer {key}"}
    return {
        "a rename": _cookie_call("PATCH", f"/v1/chats/{CHAT}",
                                 json={"title": "zebra plan on the left agent"}).status_code,
        "a key's read": client.get(f"/v1/api/chats/{CHAT}", headers=by_key).status_code,
        "a media link": _cookie_call("GET", "/v1/media/tok-plan").status_code,
        "the voice door": _cookie_call("POST", "/v1/duplex/session", json={"chat_id": CHAT}).status_code,
    }


def test_a_removed_person_sees_none_of_their_chats_and_gets_them_back(doors):
    assert _what_the_person_sees() == SEES_ALL
    assert _what_the_doors_answer(doors) == dict.fromkeys(
        ("a rename", "a key's read", "a media link", "the voice door"), 200)
    _removed(True)
    # The owner changes, reads and speaks into none of their chats there.
    assert _what_the_doors_answer(doors) == {
        "a rename": 403, "a key's read": 404, "a media link": 404, "the voice door": 403,
    }
    assert _cookie_call("DELETE", f"/v1/chats/{CHAT}").status_code == 403
    assert client.post(f"/v1/api/chats/{CHAT}/messages", json={"text": "go on"},
                       headers={"Authorization": f"Bearer {doors}"}).status_code == 404
    assert _what_the_person_sees() == {
        "the agent's list": 403,
        "every agent's list": [KEPT_CHAT],
        "the search": 403,
        "the chat by id": 403,
        "the inbox": ["Done on agent-kept", "No agent"],
        "the unread count": 2,
        "an outside link": False,
        "the Active-now widget": False,
        "the place": False,
    }
    # An admin opens every chat meanwhile.
    assert _get(f"/v1/chats/{CHAT}", sub="user-admin").status_code == 200
    _removed(False)
    assert _what_the_person_sees() == SEES_ALL
    assert _what_the_doors_answer(doors) == dict.fromkeys(
        ("a rename", "a key's read", "a media link", "the voice door"), 200)


STRANGER = "user-stranger"


def test_a_notice_that_reached_a_person_for_another_reason_stays_in_their_inbox(leaver, monkeypatch, tmp_path):
    """The inbox and its count leave out a chat's or a run's notice of an
    agent the person has no place on. A notice to everybody or to the
    admins, a share's and an app's notice stay, whichever agent sent them."""
    import config
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    (tmp_path / AGENT).mkdir()
    task_store.upsert_user(STRANGER, "stranger@test.com", "Sam Stranger", "member")
    task_store.add_user_agent(STRANGER, OTHER, roles.EDITOR, "test")
    admin = task_store.get_user("user-admin")
    as_admin = {"Cookie": "session=" + create_session_jwt(admin["sub"], admin["email"], admin["name"], "admin")}
    r = client.post("/v1/notifications", headers=as_admin, json={
        "title": "Maintenance tonight", "body": "The platform restarts at 22:00.",
        "scope": "global", "agent_slug": AGENT})
    assert r.status_code == 200, r.text
    r = _cookie_call("POST", "/v1/shares", json={"target_kind": "chat", "target_id": CHAT,
                                                 "grantee": STRANGER})
    assert r.status_code == 200, r.text
    # An app's notice, as the app's handler writes it, a notice the person
    # got while an admin, and a run's notice of the agent.
    notification_store.create_delivery(STRANGER, "From an app", "b", "info", "user", "app",
                                       agent_slug=AGENT)
    notification_store.create_delivery(STRANGER, "To the admins", "b", "info", "admin", "platform",
                                       agent_slug=AGENT)
    notification_store.create_delivery(STRANGER, "A run on agent-left", "b", "info", "user", "task",
                                       agent_slug=AGENT)
    kept = ["From an app", "Lee Leaver shared “zebra plan on the left agent” with you",
            "Maintenance tonight", "To the admins"]
    titles = sorted(d["title"] for d in _get("/v1/notifications", sub=STRANGER).json()["deliveries"])
    assert titles == kept
    assert _get("/v1/notifications/unread-count", sub=STRANGER).json()["count"] == len(kept)
    # A removed person's own old rows of the agent stay hidden; the notice
    # to everybody stays.
    _removed(True)
    titles = sorted(d["title"] for d in _get("/v1/notifications").json()["deliveries"])
    assert titles == ["Done on agent-kept", "Maintenance tonight", "No agent"]
    assert _get("/v1/notifications/unread-count").json()["count"] == 3


def test_an_admin_with_no_row_on_the_agent_holds_it(leaver, monkeypatch):
    """An admin holds every agent: a notice of an agent they hold no row on
    stays in their inbox and count, their own chat there in the list of
    every agent, and their tab hears that agent's chats after its
    revalidation."""
    from services.notifications import notification_manager as nm
    from tests.fixtures.ws_dashboard_harness import (
        FakeExecutionLayer,
        dashboard_connection,
        drain_startup,
        make_test_agent,
        run_ws_scenario,
        session_cookie,
        stub_dashboard_seams,
    )
    from ws import dashboard as dash
    admin = "user-admin"
    assert AGENT not in task_store.get_user_agent_roles(admin)
    task_store.create_chat("chat-of-the-admin", admin, AGENT, "auto")
    row = notification_store.create_delivery(admin, "Done for the admin", "the answer", "info", "user",
                                             "task", agent_slug=AGENT, chat_id="chat-of-the-admin")
    titles = [d["title"] for d in _get("/v1/notifications", sub=admin).json()["deliveries"]]
    assert "Done for the admin" in titles
    assert _get("/v1/notifications/unread-count", sub=admin).json()["count"] == len(titles)
    assert "chat-of-the-admin" in {c["id"] for c in _get("/v1/chats", sub=admin).json()["chats"]}
    # Read, so the tab opens with nothing unread.
    notification_store.mark_read(row["id"], admin)

    stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
    slug = make_test_agent()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws_:
            await drain_startup(ws_)
            (conn,) = nm.get_all_connections(admin)
            nm.set_connection_agents(admin, conn.connection_id, [], False)
            assert nm.for_chat(admin, slug) == []
            assert dash.revalidate_user(admin) == 1
            for _ in range(100):
                if nm.for_chat(admin, slug):
                    break
                await asyncio.sleep(0.05)
            assert nm.for_chat(admin, slug) == [conn]
            nm.broadcast_chat_status(admin, "chat-of-the-admin-there", "ready", agent=slug)
            for _ in range(20):
                frame = await ws_.next_frame()
                if frame.get("type") == "chat_status":
                    break
            assert frame == {"type": "chat_status", "chat_id": "chat-of-the-admin-there",
                             "status": "ready"}
    run_ws_scenario(scenario)


def test_a_notice_of_an_agent_that_is_gone_stays_in_the_inbox(leaver):
    from storage.agents import agent_store
    _removed(True)
    agent_store.delete_agent(AGENT)
    titles = sorted(d["title"] for d in _get("/v1/notifications").json()["deliveries"])
    assert titles == SEES_ALL["the inbox"]
    assert _get("/v1/notifications/unread-count").json()["count"] == 3


def test_no_turn_starts_in_a_removed_persons_chat(leaver):
    chat = task_store.get_chat(CHAT)
    # The acting role reads a person with no row as a viewer.
    assert visibility.drive_refusal(chat, PERSON, roles.VIEWER) == ""
    _removed(True)
    assert visibility.drive_refusal(chat, PERSON, roles.VIEWER) == visibility.NO_PLACE_REFUSED
    assert visibility.drive_refusal_for(_person(), chat) == visibility.NO_PLACE_REFUSED
    # An admin and the platform's own caller still drive it.
    assert visibility.drive_refusal(chat, "user-admin", roles.ADMIN, admin=True) == ""
    assert visibility.drive_refusal(chat, PERSON, roles.VIEWER, service=True) == ""
    _removed(False)
    assert visibility.drive_refusal(chat, PERSON, roles.EDITOR) == ""


def test_a_removed_persons_meeting_snapshot_and_delegated_chats_close(leaver, monkeypatch):
    from api.meetings import meetings
    from api.sharing import shares
    from api.tasks import delegation
    chat = task_store.get_chat(CHAT)
    share = {"target_kind": "chat", "chat_id": CHAT, "created_by": PERSON, "scope": "internal"}
    meeting = {"scope": visibility.SCOPE_USER, "created_by": PERSON, "moderator": AGENT}
    monkeypatch.setattr(delegation, "_require_delegation_enabled", lambda: None)

    # The person's chat on the agent they keep, the session that delegates.
    task_store.update_chat(KEPT_CHAT, session_id="s-leaver")
    task_store.update_chat(CHAT, project_id="proj-left", parent_chat_id=KEPT_CHAT)

    def sees() -> tuple:
        u = _person()
        session = UserContext(sub=PERSON, email="leaver@test.com", name="Lee", role="member",
                              agents=u.agents, agent_roles=u.agent_roles, session_id="s-leaver")
        try:
            asyncio.run(delegation.peek_delegation_session(CHAT, user=u, x_agent_name=None))
            peek = 200
        except delegation.HTTPException as e:
            peek = e.status_code
        listed = asyncio.run(delegation.list_delegation_sessions(user=session, x_agent_name=None))
        try:
            adopted = asyncio.run(delegation.adopt_project(
                delegation.AdoptProjectRequest(project_id="proj-left"), user=session,
                x_agent_name=None))["lanes"]
        except delegation.HTTPException as e:
            adopted = e.status_code
        return (shares._snapshot_viewer(u, share), meetings._can_read(meeting, u, set()), peek,
                CHAT in {s["chat_id"] for s in listed["sessions"]},
                adopted if isinstance(adopted, int) else [r["id"] for r in adopted])

    assert visibility.can_access_chat(_person(), chat)
    assert sees() == (True, True, 200, True, [CHAT])
    _removed(True)
    assert sees() == (False, False, 403, False, 404)
    _removed(False)
    assert sees() == (True, True, 200, True, [CHAT])


# ── the sweep: every reader of a chat meets the check ─────────────────────
#
# Every reference outside ``storage/`` and ``tests/`` to a function of the
# chat store that reads a chat, its messages or a person's notices is listed
# here, by the function it sits in, with its exact count and how it meets the
# check. A new reader, a new reference or a moved one fails until it is
# listed. ``get_chat`` is swept by route instead (``test_every_route_that_reads
# _a_chat_asks_the_rule``).

STORE_MODULES = ("storage/chat/db_chat_lists.py", "storage/chat/db_chats.py")
READERS = frozenset("""
    search_chats list_task_chats search_task_chats list_chats list_unread_finished_chats
    get_chats_by_ids list_chats_by_parent list_chats_by_project get_chat_by_session
    chat_ids_of_session models_of_sessions get_chat_messages get_chat_messages_page
    get_chat_messages_since get_last_chat_message_id get_last_user_message_text last_message_before
    get_last_user_message_author chat_rows_in_ranges list_tool_names get_last_todo_snapshot
    get_cost_rows get_chat_message_count list_deliveries get_unread_count
""".split())
# Writers serve no reader: they are not swept.
WRITERS = frozenset("""
    rebuild_chat_search create_chat mark_chat_read mark_turn_aborted update_chat
    rebind_chat_for_engine_switch claim_pending_history_seed claim_title_generation
    release_title_claim set_chat_title_if_unset update_chat_title_cas delete_chat
    delete_chat_bound add_chat_message add_chat_message_on add_chat_messages_batch
    update_chat_message_event_data delete_message_ranges_in delete_chat_message_ranges
    accept_chat_inputs touch_chat
""".split())
# ``get_chat`` is swept by route; the delivery readers are named in READERS.
BY_ROUTE = frozenset({"get_chat"})

CHECKS = ("asks the rule here (can_access_chat, holds_place, require_agent_access, may_open, the owner's "
          "role on the agent)")
SESSION = "the calling session's own chat: the removal closes a person's sessions on the agent"
TURN = "a turn's, a run's or a call's own work: it shows the chat to no person"
SOCKET = ("the chat a dashboard socket shows, after the socket's own check (can_access_chat at "
          "its resume and its revalidation)")
INBOX = "the store leaves out a chat's or a run's notice of an agent the person does not hold (_ON_A_HELD_AGENT)"
ACTIVE = "each row passes _shape_active_row: can_access_chat on a person's own chat, the agent list on a pool's"
KEY_ROWS = "every row passes key_turns.reachable_chat"
KEY_CHAT = "after _reached_chat"
CONTINUE = "the continued chat then meets continue_refusal, the drive rule"
CROSS = "the agents the person holds (u.agents), or the one that can_access_agent passed"
PEEK = "after the peek's check"
RUNS = "titles of runs the run rules showed (require_agent_access, _check_run_access)"
CATALOG = "the person's own chats on the agents it checks (can_access_agent), the notices as the store keeps them"
SNAPSHOT = "the share route's copy, made after can_share_chat"
SNAPSHOT_FRAME = "a person's own chat on an agent the socket holds (_can_access_agent), as for_chat answers"

SITES: dict[tuple[str, str], tuple[dict[str, int], str]] = {
    ('api/agents/chats.py', '_active_rows'): ({'get_chats_by_ids': 1, 'list_unread_finished_chats': 1}, ACTIVE),
    ('api/agents/chats.py', '_list_chats_sync'): ({'list_task_chats': 1, 'list_chats': 1}, CHECKS),
    ('api/agents/chats.py', '_search_chats_sync'): ({'search_task_chats': 1, 'search_chats': 1}, CHECKS),
    ('api/agents/chats.py', 'get_chat._job'): ({'get_chat_messages_page': 1}, CHECKS),
    ('api/agents/chats.py', 'get_chat_project._job'): ({'list_chats_by_project': 1, 'list_chats_by_parent': 1}, CHECKS),
    ('api/agents/session_reload.py', 'reload_session'): ({'get_chat_by_session': 1}, SESSION),
    ('api/cards/cards.py', '_drawing_chat'): ({'get_chat_by_session': 1}, SESSION),
    ('api/cards/cards.py', 'read_card'): ({'get_chat_by_session': 1}, CHECKS),
    ('api/checks/checks.py', 'not_a_run'): ({'get_chat_by_session': 1}, SESSION),
    ('api/checks/checks.py', '_session_chat'): ({'get_chat_by_session': 1}, SESSION),
    ('api/hooks/lifecycle.py', 'request_user_location'): ({'get_chat_by_session': 1}, SESSION),
    ('api/hooks/pins.py', '_file_pin_scope'): ({'get_chat_by_session': 1}, SESSION),
    ('api/hooks/pins.py', 'hook_app_pin'): ({'get_chat_by_session': 1}, SESSION),
    ('api/hooks/routing.py', 'resolve_hook_chat_id'): ({'get_chat_by_session': 1}, SESSION),
    ('api/notebook/notebook.py', '_surface'): ({'get_chat_by_session': 1}, SESSION),
    ('api/notifications/notifications.py', 'get_unread_count'): ({'get_unread_count': 1}, INBOX),
    ('api/notifications/notifications.py', 'list_notifications'): ({'list_deliveries': 1}, INBOX),
    ('api/phone/phone_usage.py', '_audit_trail'): ({'get_chat_by_session': 1, 'list_tool_names': 1}, TURN),
    ('api/public/chats.py', 'list_chats._job'): ({'list_chats': 1}, KEY_ROWS),
    ('api/public/chats.py', 'read_chat._job'): ({'get_chat_messages_page': 1}, KEY_CHAT),
    ('api/public/notifications.py', 'inbox._job'): ({'list_deliveries': 2}, INBOX),
    ('api/remote/chat_placement.py', 'agent_move'): ({'get_chat_by_session': 1}, SESSION),
    ('api/settings/settings.py', 'draw_settings_card'): ({'get_chat_by_session': 1}, SESSION),
    ('api/tasks/continuations.py', 'create_continuation'): ({'get_chat_by_session': 1}, SESSION),
    ('api/tasks/delegation.py', '_caller_visibility'): ({'get_chat_by_session': 1}, SESSION),
    ('api/tasks/delegation.py', '_resolve_continued_chat'): ({'get_chat_by_session': 1}, CONTINUE),
    ('api/tasks/delegation.py', '_spawn'): ({'get_chat_by_session': 1}, SESSION),
    ('api/tasks/delegation.py', 'adopt_project'): ({'list_chats_by_project': 1}, CHECKS),
    ('api/tasks/delegation.py', 'list_delegation_sessions._gather'): ({'list_chats': 1, 'list_chats_by_parent': 1}, CHECKS),
    ('api/tasks/delegation.py', 'list_delegation_sessions._gather_cross'): ({'list_chats': 1, 'list_task_chats': 1}, CROSS),
    ('api/tasks/delegation.py', 'peek_delegation_session._peek'): ({'get_chat_messages': 1}, PEEK),
    ('api/tasks/delegation.py', 'session_continue_refusal'): ({'get_chat_by_session': 1}, SESSION),
    ('api/tasks/task_access.py', '_check_callback_anchor'): ({'get_chat_by_session': 1}, SESSION),
    ('api/tasks/task_views.py', '_label_run_targets'): ({'get_chats_by_ids': 1}, RUNS),
    ('api/tasks/tasks.py', 'get_current_session'): ({'get_chat_by_session': 3}, SESSION),
    ('api/tasks/tasks.py', 'update_task_on_complete'): ({'get_chat_by_session': 1}, SESSION),
    ('core/config/spender.py', 'asker_spender'): ({'get_chat_by_session': 1}, SESSION),
    ('core/config/task_config_builder.py', '_note_no_review'): ({'get_chat_by_session': 1}, SESSION),
    ('core/config/task_config_builder.py', '_task_session_reads'): ({'get_chat_by_session': 1}, SESSION),
    ('core/config/task_config_builder.py', 'prompt_edit_refusal'): ({'get_chat_by_session': 1}, SESSION),
    ('core/events/fees_between_turns.py', '_count_by_record'): ({'get_chat_by_session': 1}, TURN),
    ('core/events/pump_persist.py', '_save_turn_blocks._job'): ({'get_last_chat_message_id': 2}, TURN),
    ('core/events/stream_pump.py', '_submit_turn_start._job'): ({'get_last_chat_message_id': 1}, TURN),
    ('core/events/wake_capture.py', 'capture_wake_turn'): ({'get_chat_by_session': 1}, TURN),
    ('core/layers/cli/remote.py', '_arm_cancelled_context'): ({'get_chat_by_session': 1}, TURN),
    ('core/layers/codex/goals.py', 'apply_goal_events_oob'): ({'get_chat_by_session': 1}, TURN),
    ('core/layers/codex/plan_review.py', 'queue_plan_review'): ({'get_chat_by_session': 1}, TURN),
    ('core/layers/codex/remote.py', '_reseed_after_revive'): ({'get_chat_by_session': 1}, TURN),
    ('core/layers/codex/resume.py', 'can_resume_session'): ({'get_chat_by_session': 1}, TURN),
    ('core/layers/direct/layer.py', '_rebuild_history_from_db'): ({'get_chat_by_session': 1, 'get_chat_messages': 1}, TURN),
    ('core/remote/remote_abort.py', '_soft_interrupt_watchdog'): ({'get_chat_by_session': 1}, TURN),
    ('core/remote/remote_resume.py', '_built_elsewhere'): ({'get_chat_by_session': 1}, TURN),
    ('core/remote/remote_resume.py', '_resume_target'): ({'get_chat_by_session': 1}, TURN),
    ('core/remote/upload_inflight.py', 'tell_chat._facts'): ({'get_chat_by_session': 1}, TURN),
    ('core/session/cut_turn.py', 'read_back'): ({'get_chat_messages': 1}, TURN),
    ('core/session/engine_prompts.py', '_surface'): ({'get_chat_by_session': 1}, TURN),
    ('core/session/history_seed.py', 'build_history_seed'): ({'get_chat_messages': 1}, TURN),
    ('core/session/otodock_session.py', 'list_local_sessions'): ({'list_chats': 1}, CHECKS),
    ('core/session/session_delivery.py', 'deliver_prompt'): ({'get_chat_by_session': 1}, TURN),
    ('core/session/sibling_awareness.py', 'chat_id_for_session_sync'): ({'get_chat_by_session': 1}, TURN),
    ('services/apps/audience.py', '_compute'): ({'list_chats_by_project': 1}, CHECKS),
    ('services/apps/audience.py', '_scope_access'): ({'list_chats_by_project': 1}, CHECKS),
    ('services/apps/catalog.py', 'snapshot'): ({'list_chats': 1, 'list_deliveries': 1}, CATALOG),
    ('services/apps/person_render.py', '_their_chat'): ({'chat_ids_of_session': 1}, SESSION),
    ('services/checks/evaluator.py', 'on_turn_end'): ({'get_last_user_message_text': 1}, TURN),
    ('services/checks/evaluator.py', 'resolve_target'): ({'get_chat_by_session': 1}, TURN),
    ('services/checks/evaluator.py', 'run_by_hand'): ({'get_last_user_message_text': 2}, TURN),
    ('services/checks/kinds/judge_kind.py', '_last_assistant'): ({'get_chat_messages': 1}, TURN),
    ('services/engines/pool_bindings.py', 'sessions_on'): ({'models_of_sessions': 1}, TURN),
    ('services/engines/pool_select.py', '_scope_facts'): ({'get_chat_by_session': 1}, TURN),
    ('services/mcp/result_files.py', '_file_card'): ({'get_chat_by_session': 1}, SESSION),
    ('services/oauth/token_refusals.py', '_say'): ({'get_chat_by_session': 1}, SESSION),
    ('services/phone/in_session_calls.py', 'eligible_chat'): ({'get_chat_by_session': 1}, TURN),
    ('services/phone/people.py', 'words_of'): ({'get_chat_messages': 1}, TURN),
    ('services/phone/wrapup.py', '_last_text'): ({'get_chat_messages': 1}, TURN),
    ('services/phone/wrapup.py', 'after_call'): ({'get_chat_messages': 1}, TURN),
    ('services/phone/wrapup.py', 'resume_after_boot'): ({'get_chat_messages': 1}, TURN),
    ('services/remote/account_closing.py', '_sessions_to_close'): ({'get_chat_by_session': 1}, TURN),
    ('services/remote/compute_bootstrap.py', '_may_come_back'): ({'get_chat_by_session': 1}, TURN),
    ('services/remote/machine_sessions.py', '_chat_and_record'): ({'get_chat_by_session': 1}, TURN),
    ('services/remote/machine_sessions.py', '_claim_facts'): ({'get_chat_by_session': 1, 'get_last_user_message_text': 1}, TURN),
    ('services/remote/machine_sessions.py', '_refused_there'): ({'get_chat_by_session': 1}, TURN),
    ('services/remote/machine_sessions.py', 'end_away_turn'): ({'get_chat_by_session': 1}, TURN),
    ('services/scheduler/continue_pass.py', '_tool_calls_since'): ({'get_chat_messages': 1}, TURN),
    ('services/scheduler/delivery.py', '_chat_after_release'): ({'get_chat_by_session': 1}, TURN),
    ('services/scheduler/delivery.py', '_do_deliver'): ({'get_chat_by_session': 1}, TURN),
    ('services/scheduler/delivery_identity.py', 'resolve_delivery_person'): ({'get_chat_by_session': 1}, TURN),
    ('services/scheduler/firing.py', '_fire_continuation'): ({'get_last_chat_message_id': 1}, TURN),
    ('services/scheduler/firing.py', '_handed_over_at'): ({'get_last_chat_message_id': 1}, TURN),
    ('services/scheduler/lanes.py', '_collect_lane_output_since'): ({'get_chat_messages_since': 1}, TURN),
    ('services/scheduler/lanes.py', '_collect_task_output'): ({'get_chat_messages': 1}, TURN),
    ('services/scheduler/lanes.py', 'user_rows_after'): ({'get_chat_messages': 1}, TURN),
    ('services/scheduler/run_readopt.py', '_chat_of'): ({'get_chat_by_session': 1}, TURN),
    ('services/scheduler/run_readopt.py', '_kept_rows'): ({'chat_rows_in_ranges': 1}, TURN),
    ('services/scheduler/run_readopt.py', '_lane_state'): ({'get_last_chat_message_id': 1}, TURN),
    ('services/scheduler/run_readopt.py', '_lost_standing'): ({'get_chat_by_session': 2}, TURN),
    ('services/scheduler/run_readopt.py', '_machine_resume_pass'): ({'get_chat_by_session': 1}, TURN),
    ('services/scheduler/run_recovery.py', 'start_cursor'): ({'last_message_before': 1}, TURN),
    ('services/scheduler/task_run.py', '_open_round._start_round'): ({'get_last_chat_message_id': 1}, TURN),
    ('services/scheduler/task_run.py', 'admitted'): ({'get_last_chat_message_id': 1}, TURN),
    ('services/scheduler/task_run.py', 'failed'): ({'get_last_chat_message_id': 1}, TURN),
    ('services/sharing/chat_snapshot.py', '_write'): ({'get_chat_messages': 1}, SNAPSHOT),
    ('services/title_generator.py', '_first_turn_texts'): ({'get_chat_messages': 1}, TURN),
    ('services/tool_jobs/jobs.py', 'open_job'): ({'get_chat_by_session': 1}, SESSION),
    ('ws/dashboard.py', '_chat_status_snapshot_frame'): ({'get_chats_by_ids': 1}, SNAPSHOT_FRAME),
    ('ws/dashboard.py', 'run'): ({'get_unread_count': 1}, INBOX),
    ('ws/dashboard_cancelled.py', 'cancelled_context'): ({'get_chat_messages': 1}, SOCKET),
    ('ws/dashboard_chat_resume.py', '_resume_inflight._inflight_job'): ({'get_chat_messages_page': 1}, SOCKET),
    ('ws/dashboard_chat_resume.py', '_resume_read'): ({'get_chat_messages': 1}, SOCKET),
    ('ws/dashboard_chat_resume.py', '_resume_read._delta_job'): ({'get_chat_messages_since': 1}, SOCKET),
    ('ws/dashboard_chat_resume.py', '_resume_read._history_job'): ({'get_chat_messages': 1, 'get_chat_messages_page': 1}, SOCKET),
    ('ws/dashboard_chat_send.py', '_handle_claimed_chat._send_job'): ({'get_last_user_message_author': 1}, SOCKET),
    ('ws/dashboard_chat_send.py', '_prepared_prompt._job'): ({'get_last_user_message_author': 1}, SOCKET),
    ('ws/dashboard_chat_state.py', '_build_chat_restore'): ({'get_last_todo_snapshot': 1}, SOCKET),
    ('ws/dashboard_chat_state.py', '_chat_cost'): ({'get_cost_rows': 1}, SOCKET),
    ('ws/dashboard_dispatch.py', '_on_warmup'): ({'get_unread_count': 1}, INBOX),
    ('ws/dashboard_restart.py', 'history_and_rewarm._history_job'): ({'get_chat_messages': 1, 'get_chat_messages_page': 1}, SOCKET),
    ('ws/dashboard_server_events.py', '_item_chat'): ({'get_chat_by_session': 1}, SOCKET),
    ('ws/duplex_attach.py', '_feed_interactive'): ({'get_chat_messages': 1}, SOCKET),
    ('ws/duplex_attach.py', '_resolve'): ({'get_chat_messages': 1}, SOCKET),
    ('ws/duplex_attach.py', '_run_interactive_utterance'): ({'get_chat_messages': 1}, SOCKET),
    ('ws/phone.py', '_validated_reuse_sid'): ({'get_chat_by_session': 1}, TURN),
    ('ws/phone.py', '_warmup_reuse'): ({'get_chat_by_session': 1}, TURN),
}

# Routes that read a chat by id and reach none of the rule's names, each with
# its reason. The walk follows the handler and the module's own functions; a
# helper in another module between the handler and the read is named in
# ROUTE_GUARDS. It reads names, not paths: a route of a module whose other
# functions ask the rule passes even when its own path forgot to (the chats
# routes), and the behaviour tests above hold those.
ROUTE_GUARDS = frozenset({
    "can_access_chat", "may_open_chat", "holds_place", "require_agent_access", "can_access_agent",
    "may_open", "drive_refusal", "drive_refusal_for", "reaches", "reachable_chat", "_reached_chat",
    "_check_run_access", "require_agent", "sub_can_share_chat", "_load_snapshot_share",
    "_snapshot_viewer",
})
ROUTES_WITHOUT_A_CHECK: dict[tuple[str, str], str] = {
    ("api/hooks/permission.py", "hook_permission"): SESSION,
    ("api/hooks/pins.py", "hook_app_open"): SESSION,
    ("api/mcp/tool_jobs.py", "cancel_tool_job"): (
        "the job's own chat, named by reference"),
    ("api/phone/phone_usage.py", "report_duplex_usage"): TURN,
    ("api/remote/chat_placement.py", "agent_move"): SESSION,
}


def _sources(roots: tuple[str, ...] = (".",)) -> list[tuple[str, ast.Module]]:
    out = []
    for path in tracked_files(roots, (".py",), root=PROXY_DIR):
        rel = path.relative_to(PROXY_DIR).as_posix()
        if rel.startswith(("storage/", "tests/")):
            continue
        out.append((rel, ast.parse(path.read_text())))
    return out


def test_every_function_of_the_chat_store_is_a_reader_or_a_writer():
    public = set()
    for module in STORE_MODULES:
        tree = ast.parse((PROXY_DIR / module).read_text())
        public |= {n.name for n in tree.body
                   if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")}
    assert public - (READERS | WRITERS | BY_ROUTE) == set()
    assert (READERS | WRITERS | BY_ROUTE) - public == {"list_deliveries", "get_unread_count"}


def _references() -> dict[tuple[str, str], dict[str, int]]:
    found: dict[tuple[str, str], Counter] = {}

    def visit(rel: str, node: ast.AST, func: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(rel, child, f"{func}.{child.name}" if func else child.name)
                continue
            name = (child.attr if isinstance(child, ast.Attribute)
                    else child.id if isinstance(child, ast.Name) else None)
            if name in READERS:
                found.setdefault((rel, func or "<module>"), Counter())[name] += 1
            visit(rel, child, func)

    for rel, tree in _sources():
        visit(rel, tree, "")
    return {key: dict(c) for key, c in found.items()}


def test_every_reader_of_a_chat_is_listed_with_how_it_meets_the_check():
    found = _references()
    listed = {key: counts for key, (counts, _) in SITES.items()}
    assert {k: v for k, v in found.items() if listed.get(k) != v} == {}
    assert {k: v for k, v in listed.items() if found.get(k) != v} == {}


def test_every_route_that_reads_a_chat_asks_the_rule():
    unchecked = set()
    for rel, tree in _sources(("api", "ws")):
        funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name, fn in funcs.items():
            if not any(isinstance(target := (d.func if isinstance(d, ast.Call) else d), ast.Attribute)
                       and isinstance(target.value, ast.Name) and target.value.id == "router"
                       for d in fn.decorator_list):
                continue
            seen: set[str] = set()
            todo, reach = [name], set()
            while todo:
                cur = todo.pop()
                if cur in seen or cur not in funcs:
                    continue
                seen.add(cur)
                names = {x.attr if isinstance(x, ast.Attribute) else x.id for x in ast.walk(funcs[cur])
                         if isinstance(x, (ast.Attribute, ast.Name))}
                reach |= names
                todo.extend(n for n in names if n in funcs)
            if "get_chat" in reach and not reach & ROUTE_GUARDS:
                unchecked.add((rel, name))
    assert unchecked == set(ROUTES_WITHOUT_A_CHECK)


# ── the frames of a chat on an agent the person left ─────────────────────


def _connection(agents=(AGENT, OTHER)):
    from services.notifications import notification_manager as nm
    queue, live = asyncio.Queue(), nm.LiveQueue()
    nm.register_user_connection(PERSON, "conn-leaver", queue, live_queue=live, agents=agents)
    nm.set_catalog_subscription(PERSON, "conn-leaver", AGENT, "sessions", True)
    return queue, live


def _drained(queue, live) -> list[str]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait()["type"])
    while len(live):
        out.append(live._items.popleft()["type"])
    return sorted(out)


def _every_frame_of_the_chat() -> None:
    """A turn an admin runs in the person's chat: each frame its loops send."""
    from core.events import input_queue
    from services.notifications import notification_manager as nm
    nm.broadcast_chat_status(PERSON, CHAT, "streaming", agent=AGENT)
    nm.broadcast_chat_title(PERSON, CHAT, "Harbour budget, revised", agent=AGENT)
    nm.broadcast_chat_read(PERSON, CHAT, agent=AGENT)
    nm.broadcast_engine_switched(PERSON, CHAT, "codex-cli", "m", agent=AGENT)
    nm.broadcast_goal_update(PERSON, CHAT, None, agent=AGENT)
    nm.broadcast_chat_rows(PERSON, CHAT, AGENT)
    nm.broadcast_chat_moved(PERSON, AGENT, "user-admin", {"chat_id": CHAT})
    q = input_queue.get(CHAT)
    q.owner_sub, q.agent = PERSON, AGENT
    input_queue.fan_out(CHAT, {"type": "input_queue"})


@pytest.mark.asyncio
async def test_a_removed_person_hears_nothing_of_a_turn_an_admin_starts_in_their_chat(leaver, loop_db_guard):
    from services.notifications import notification_manager as nm
    queue, live = _connection()
    try:
        _every_frame_of_the_chat()
        heard = _drained(queue, live)
        assert {"chat_status", "title_updated", "chat_read", "engine_switched", "goal_update",
                "chat_rows", "chat_moved", "input_queue", "catalog"} <= set(heard), heard
        # The removal: the socket's revalidation reads the person's agents
        # again (``set_connection_agents``, on the loop).
        await asyncio.to_thread(_removed, True)
        nm.set_connection_agents(PERSON, "conn-leaver", [OTHER], False)
        with loop_db_guard.active():
            _every_frame_of_the_chat()
        assert _drained(queue, live) == []
        # The "finished" ping asks the place off the loop, a push included.
        sent: list = []
        _real = nm._safe_put

        async def _put(q, frame):
            sent.append(frame)
            await _real(q, frame)
        import unittest.mock as um
        with um.patch.object(nm, "_safe_put", _put):
            await nm.fire_ephemeral(PERSON, "Done", "The answer", CHAT, interactive=True)
        assert sent == [] and _drained(queue, live) == []
        # A chat of an agent the person keeps still reaches them.
        nm.broadcast_chat_status(PERSON, KEPT_CHAT, "streaming", agent=OTHER)
        assert _drained(queue, live) == ["chat_status"]
    finally:
        nm.unregister_user_connection(PERSON, "conn-leaver")


def test_a_connection_whose_agents_were_never_set_hears_of_no_chat(leaver):
    from services.notifications import notification_manager as nm
    queue = asyncio.Queue()
    nm.register_user_connection(PERSON, "conn-bare", queue)
    try:
        conn = nm.get_connection(PERSON, "conn-bare")
        assert not conn.every_agent and nm.for_chat(PERSON, AGENT) == []
        nm.broadcast_chat_status(PERSON, CHAT, "streaming", agent=AGENT)
        assert queue.empty()
        nm.set_connection_agents(PERSON, "conn-bare", [], True)
        assert nm.for_chat(PERSON, AGENT) == [conn] and nm.for_chat(PERSON, "") == [conn]
    finally:
        nm.unregister_user_connection(PERSON, "conn-bare")


# ── a dashboard socket of the person ──────────────────────────────────────


def _socket_world(monkeypatch):
    import ws.dashboard  # noqa: F401  (resolves the dashboard and dashboard_chat cycle)
    from tests.fixtures.ws_dashboard_harness import (
        FakeExecutionLayer,
        make_test_agent,
        session_cookie,
        stub_dashboard_seams,
    )
    layer = FakeExecutionLayer()
    stub_dashboard_seams(monkeypatch, layer)
    left, kept = make_test_agent(), make_test_agent()
    for slug in (left, kept):
        task_store.add_user_agent("user-viewer", slug, roles.EDITOR, "test")
    cookie = session_cookie("user-viewer", "viewer@test.com", "Viewer User", "member")
    return layer, left, kept, cookie


async def _closed(ws_, timeout: float = 5.0):
    for _ in range(int(timeout / 0.05)):
        if ws_.closed is not None:
            return ws_.closed
        await asyncio.sleep(0.05)
    raise AssertionError("the socket never closed")


def _place(slug: str, on: bool) -> None:
    if on:
        task_store.add_user_agent("user-viewer", slug, roles.EDITOR, "test")
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM user_agents WHERE sub='user-viewer' AND agent=%s", (slug,))
        conn.commit()


def test_a_tab_showing_the_chat_closes_when_its_person_is_removed(temp_db, monkeypatch):
    """The offboarding wake revalidates the socket at once: the chat it
    shows is one the person may no longer open, so it closes, and its notify
    queues and its place in the registry go with it."""
    from core.session.session_state import _dashboard_notify_queues
    from services.notifications import notification_manager as nm
    from tests.fixtures.ws_dashboard_harness import (
        dashboard_connection,
        drain_startup,
        run_ws_scenario,
        warm_new_chat,
    )
    from ws import dashboard as dash
    layer, left, _kept, cookie = _socket_world(monkeypatch)

    async def scenario():
        async with dashboard_connection(cookie) as ws_:
            await drain_startup(ws_)
            _chat_id, sid = await warm_new_chat(ws_, layer, left)
            assert sid in _dashboard_notify_queues and nm.for_chat("user-viewer", left)
            await asyncio.to_thread(_place, left, False)
            assert dash.revalidate_user("user-viewer") == 1
            await ws_.expect({"type": "error", "message": "You no longer have access to this chat."})
            assert await _closed(ws_) == (1000, "access changed")
        assert sid not in _dashboard_notify_queues
        assert nm.get_all_connections("user-viewer") == []
    run_ws_scenario(scenario)


def test_a_person_added_again_hears_of_the_agent_after_the_next_revalidation(temp_db, monkeypatch):
    """A socket that shows a chat of an agent the person keeps stays open at
    the removal; its connection hears of the other agent's chats no more.
    Added again, it hears again from its next revalidation (the minute's
    tick, or a wake), never sooner: no frame is expected inside that minute."""
    from services.notifications import notification_manager as nm
    from tests.fixtures.ws_dashboard_harness import (
        dashboard_connection,
        drain_startup,
        run_ws_scenario,
        warm_new_chat,
    )
    from ws import dashboard as dash
    layer, left, kept, cookie = _socket_world(monkeypatch)

    async def scenario():
        async with dashboard_connection(cookie) as ws_:
            await drain_startup(ws_)
            await warm_new_chat(ws_, layer, kept)
            assert nm.for_chat("user-viewer", left)
            await asyncio.to_thread(_place, left, False)
            assert dash.revalidate_user("user-viewer") == 1
            for _ in range(100):
                if not nm.for_chat("user-viewer", left):
                    break
                await asyncio.sleep(0.05)
            assert nm.for_chat("user-viewer", left) == [] and nm.for_chat("user-viewer", kept)
            assert ws_.closed is None
            await asyncio.to_thread(_place, left, True)
            await asyncio.sleep(0.3)
            assert nm.for_chat("user-viewer", left) == []
            assert dash.revalidate_user("user-viewer") == 1
            for _ in range(100):
                if nm.for_chat("user-viewer", left):
                    break
                await asyncio.sleep(0.05)
            assert nm.for_chat("user-viewer", left)
    run_ws_scenario(scenario)


# ── the sweep: every loop over a person's connections ─────────────────────
#
# A chat's frames reach a person's connections through ``connections.for_chat``
# (or ``hears_of``, ``push_live(chat_agent=)``, ``push_catalog`` with an
# agent). Every other reference to the registry or to a chat's audience,
# outside ``services/notifications/connections.py``, is listed here with its
# count and why it sends no chat of an agent the person left: a loop that
# reads ``_user_connections`` for a chat's frame fails here, as no other test
# would.

CONNECTION_NAMES = frozenset({"chat_status_targets", "_user_connections", "get_all_connections",
                              "get_active_connections"})
FOR_CHAT = "the chat's frames go through for_chat or hears_of"
CONNECTION_SITES: dict[tuple[str, str], tuple[dict[str, int], str]] = {
    ("api/hooks/pins.py", "hook_app_open"): (
        {"get_all_connections": 1}, "an app opened on the screens of the session's own person, not a chat"),
    ("core/events/input_queue.py", "audience"): (
        {"chat_status_targets": 1}, "the chips' push takes the chat's agent (push_live chat_agent)"),
    ("services/apps/catalog.py", "_chat_targets"): (
        {"chat_status_targets": 1}, "push_catalog takes the agent and asks hears_of"),
    ("services/notifications/chat_broadcasts.py", "broadcast_chat_status"): ({"chat_status_targets": 1}, FOR_CHAT),
    ("services/notifications/chat_broadcasts.py", "broadcast_chat_read"): ({"chat_status_targets": 1}, FOR_CHAT),
    ("services/notifications/chat_broadcasts.py", "broadcast_engine_switched"): (
        {"chat_status_targets": 1}, FOR_CHAT),
    ("services/notifications/chat_broadcasts.py", "broadcast_chat_title"): ({"chat_status_targets": 1}, FOR_CHAT),
    ("services/notifications/chat_broadcasts.py", "chat_focused_subs"): (
        {"_user_connections": 1}, "the subs of focused tabs, each asked for read access by its caller"),
    ("services/notifications/chat_broadcasts.py", "_send_move_frame"): (
        {"chat_status_targets": 1, "_user_connections": 1},
        "hears_of on the audience; a focused reader is asked for read access by the caller"),
    ("services/notifications/file_updates.py", "_send_file_updates._audience"): (
        {"_user_connections": 1}, "a file of the agent, sent to the agent's members (resolve_targets)"),
    ("services/notifications/file_updates.py", "tell_refused_save"): (
        {"_user_connections": 1}, "the pass's own person, after the WOPI route judged the pass and its document"),
    ("services/notifications/file_updates.py", "_send_file_updates"): (
        {"_user_connections": 2}, "a file of the agent, sent to the agent's members (resolve_targets)"),
    ("services/notifications/notification_manager.py", "fire_ephemeral"): (
        {"get_active_connections": 1, "get_all_connections": 1},
        "after _may_hear_of_chat, the place read off the loop"),
    ("services/notifications/notification_manager.py", "_deliver_to_user"): (
        {"get_active_connections": 1, "get_all_connections": 1},
        "a notice's live delivery; a chat's or a run's notice is kept from the inbox by the store"),
    ("services/sharing/share_inbox.py", "send"): (
        {"get_all_connections": 2}, "the person's share inbox, not a chat"),
    ("ws/satellite.py", "_deliver"): (
        {"get_all_connections": 1}, "a computer's own event to its people, not a chat"),
}


def test_every_loop_over_a_persons_connections_is_listed():
    found: dict[tuple[str, str], Counter] = {}

    def visit(rel: str, node: ast.AST, func: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(rel, child, f"{func}.{child.name}" if func else child.name)
                continue
            if isinstance(child, ast.ImportFrom):
                continue
            name = (child.attr if isinstance(child, ast.Attribute)
                    else child.id if isinstance(child, ast.Name) else None)
            if name in CONNECTION_NAMES:
                found.setdefault((rel, func or "<module>"), Counter())[name] += 1
            visit(rel, child, func)

    for rel, tree in _sources():
        if rel == "services/notifications/connections.py":
            continue
        visit(rel, tree, "")
    seen = {key: dict(c) for key, c in found.items()}
    listed = {key: counts for key, (counts, _) in CONNECTION_SITES.items()}
    assert {k: v for k, v in seen.items() if listed.get(k) != v} == {}
    assert {k: v for k, v in listed.items() if seen.get(k) != v} == {}


def test_the_connect_snapshot_names_no_chat_of_an_agent_the_socket_does_not_hold(leaver, monkeypatch):
    import types

    import ws.dashboard as dash
    from services.delegation import lane_status
    monkeypatch.setattr(lane_status, "working_chat_ids", lambda: [CHAT, KEPT_CHAT])

    def snapshot(agents: list[str]) -> list[str]:
        socket = types.SimpleNamespace(user_sub=PERSON, user_role="member", user_agents=agents,
                                       agent_roles={a: roles.EDITOR for a in agents})
        socket._can_access_agent = lambda name: dash.DashboardConnection._can_access_agent(socket, name)
        frame = asyncio.run(dash.DashboardConnection._chat_status_snapshot_frame(socket))
        return sorted(frame["chat_ids"])

    assert snapshot([AGENT, OTHER]) == sorted([CHAT, KEPT_CHAT])
    assert snapshot([OTHER]) == [KEPT_CHAT]


def test_the_cli_resume_list_asks_the_owners_place(leaver, monkeypatch):
    from core.session import otodock_session

    async def _owner(machine_id):
        return {"id": machine_id}, PERSON, task_store.get_user(PERSON)
    monkeypatch.setattr(otodock_session, "_owner_for_machine", _owner)
    args = {"agent": AGENT, "execution_path": "claude-code-cli"}
    assert "chats" in asyncio.run(otodock_session.list_local_sessions("m-leaver", args))
    _removed(True)
    with pytest.raises(otodock_session.OtodockSessionError, match="You do not have access"):
        asyncio.run(otodock_session.list_local_sessions("m-leaver", args))

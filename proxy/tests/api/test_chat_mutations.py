"""Chat/task-history rename + delete — permissions, sanitization, guards.

PATCH/DELETE /v1/chats/{id} gate on can_access_chat AND can_mutate_chat:
task-history chats (any chat with a task_runs row — ``task-`` ids and
uuid delegate workers alike) follow the task matrix (manager any / editor
own / viewer none; user-scope creator-only); shared-only ``agent::`` chats
are editor+; everything else owner-only. Deleting a chat with a live
(running|pending) run 409s — an EXISTS over ALL runs, so a pending run on a
multi-run worker chat can't hide behind a completed "latest". Titles are
sanitized (bidi/zero-width/control strip, 160-cp clip) and fan out via
broadcast_chat_title. Listings + search stamp can_rename/can_delete with
the same logic.
"""

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app import app
from auth.providers import UserContext, get_current_user
from core import drain
from storage import database as task_store
from storage.agents import agent_store
from tests.tasks._run_rows import set_status

client = TestClient(app)

AGENT = "agent-mut"


def _user(sub="user-alice", role="member", agent_role="editor", agents=(AGENT,)):
    return UserContext(
        sub=sub, email=f"{sub}@test.com", name=sub, role=role,
        agents=list(agents),
        agent_roles={a: agent_role for a in agents},
    )


ADMIN = _user("user-root", role="admin")
MANAGER = _user("user-mgr", agent_role="manager")
EDITOR = _user("user-ed", agent_role="editor")
EDITOR2 = _user("user-ed2", agent_role="editor")
VIEWER = _user("user-view", agent_role="viewer")


@pytest.fixture
def _as():
    def setup(user: UserContext):
        app.dependency_overrides[get_current_user] = lambda: user
    yield setup
    app.dependency_overrides.pop(get_current_user, None)


def _mk_task_chat(*, scope="agent", created_by=None, status="completed",
                  chat_id=None, task_id=None, prompt="check backups"):
    """A task-run chat: ``task-{run}`` id by default, or an explicit uuid id
    (chat-surface delegate worker shape)."""
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    cid = chat_id or f"task-{run_id}"
    owner = created_by if scope == "user" and created_by else f"task::{AGENT}"
    task_store.create_chat(cid, owner, AGENT)
    task_store.create_run(run_id, task_id or f"t-{uuid.uuid4().hex[:8]}",
                          AGENT, "schedule", None, prompt,
                          scope=scope, created_by=created_by)
    set_status(run_id, status=status, chat_id=cid,
               started_at="2026-07-12T00:00:00+00:00")
    task_store.add_chat_message(cid, "user", prompt)
    return cid, run_id


# ---------------------------------------------------------------------------
# View: the task-run branch of can_access_chat (REST parity with the listing)
# ---------------------------------------------------------------------------

def test_agent_scoped_run_chat_opens_from_the_editor_tier(temp_db, _as):
    # What the agent does on its own behalf: an editor reads it, a viewer
    # does not.
    cid, _ = _mk_task_chat(created_by="user-ed")
    _as(EDITOR2)
    assert client.get(f"/v1/chats/{cid}").status_code == 200
    _as(VIEWER)
    assert client.get(f"/v1/chats/{cid}").status_code == 403


def test_user_scoped_run_chat_creator_only(temp_db, _as):
    cid, _ = _mk_task_chat(scope="user", created_by="user-ed")
    _as(EDITOR)
    assert client.get(f"/v1/chats/{cid}").status_code == 200
    _as(EDITOR2)
    assert client.get(f"/v1/chats/{cid}").status_code == 403


# ---------------------------------------------------------------------------
# Mutation matrix — task-history chats (rename PATCH as the probe)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("user,expected", [
    (ADMIN, 200), (MANAGER, 200), (EDITOR, 200), (EDITOR2, 403), (VIEWER, 403),
])
def test_agent_scope_matrix(temp_db, _as, user, expected):
    cid, _ = _mk_task_chat(created_by="user-ed")
    _as(user)
    r = client.patch(f"/v1/chats/{cid}", json={"title": "renamed"})
    assert r.status_code == expected, r.text


def test_user_scope_creator_only_even_for_manager(temp_db, _as):
    cid, _ = _mk_task_chat(scope="user", created_by="user-ed")
    _as(MANAGER)
    assert client.patch(f"/v1/chats/{cid}", json={"title": "x"}).status_code == 403
    _as(EDITOR)
    assert client.patch(f"/v1/chats/{cid}", json={"title": "x"}).status_code == 200


def test_an_admin_deletes_a_persons_run_chat_and_never_renames_it(temp_db, _as):
    """The rule of the task itself (``auth/automations``): stopping is an
    admin's at the dashboard, changing is its person's alone; the flags the
    same."""
    cid, _ = _mk_task_chat(scope="user", created_by="user-ed")
    _as(ADMIN)
    assert client.patch(f"/v1/chats/{cid}", json={"title": "x"}).status_code == 403
    from api.agents.chats import can_mutate_chat
    from auth import automations
    chat = task_store.get_chat(cid)
    assert can_mutate_chat(ADMIN, chat) and not can_mutate_chat(ADMIN, chat, act=automations.USE)
    assert client.delete(f"/v1/chats/{cid}").status_code == 200


def test_a_session_with_no_person_changes_no_runs_chat(temp_db):
    from api.agents.chats import can_mutate_chat
    from auth import automations
    cid, _ = _mk_task_chat(scope="agent", created_by="user-ed")
    chat = task_store.get_chat(cid)
    nobody = UserContext(sub="session:s-1", email="", name="", role="agent", is_api_key=True,
                         session_id="s-1", agent=chat["agent"])
    assert not any(can_mutate_chat(nobody, chat, act=a) for a in (automations.USE, automations.STOP))


def test_a_lane_is_judged_by_its_first_round_at_every_door(temp_db):
    """The agent's own first round, a person's later one at their scope: the
    rename, the delete and the list's flags read the first, as the drive rule
    and the build do."""
    from api.agents.chats import _stamp_mutation_flags, can_mutate_chat
    from auth import automations
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, f"task::{AGENT}", AGENT, origin="delegated")
    for run_id, scope, by, at in (("r-first", "agent", AGENT, "2026-07-12T00:00:00+00:00"),
                                  ("r-newer", "user", "user-ed", "2026-07-13T00:00:00+00:00")):
        task_store.create_run(run_id, f"t-{run_id}", AGENT, "delegate", None, "go", task_type="delegate",
                              scope=scope, created_by=by)
        task_store.update_run(run_id, chat_id=cid, started_at=at)
    chat = task_store.get_chat(cid)
    assert not any(can_mutate_chat(EDITOR, chat, act=a) for a in (automations.USE, automations.STOP))
    row = dict(chat)
    _stamp_mutation_flags(EDITOR, [row])
    assert not row["can_delete"] and not row["can_rename"]
    assert can_mutate_chat(MANAGER, chat)


def test_uuid_delegate_worker_follows_matrix(temp_db, _as):
    # Chat-surface worker: plain-uuid chat id WITH a run row — the matrix must
    # key on run existence, never the id prefix.
    cid, _ = _mk_task_chat(chat_id=str(uuid.uuid4()), created_by="user-ed")
    _as(MANAGER)
    assert client.patch(f"/v1/chats/{cid}", json={"title": "mgr"}).status_code == 200
    _as(VIEWER)
    assert client.patch(f"/v1/chats/{cid}", json={"title": "v"}).status_code == 403


def test_plain_chat_owner_only(temp_db, _as):
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    _as(EDITOR)
    assert client.patch(f"/v1/chats/{cid}", json={"title": "mine"}).status_code == 200
    _as(MANAGER)  # manager ≠ owner and no run row → owner-only rule
    assert client.patch(f"/v1/chats/{cid}", json={"title": "not-mine"}).status_code == 403


def test_shared_only_chat_editor_plus(temp_db, _as):
    agent_store.create_agent("so-mut", "SO", collaborative=False,
                             default_scope="agent")
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "agent::so-mut", "so-mut")
    viewer = _user("user-v2", agent_role="viewer", agents=("so-mut",))
    editor = _user("user-e2", agent_role="editor", agents=("so-mut",))
    _as(viewer)
    # Viewers keep READ access to the shared history…
    assert client.get(f"/v1/chats/{cid}").status_code == 200
    # …but no longer mutate it (they previously could delete).
    assert client.patch(f"/v1/chats/{cid}", json={"title": "v"}).status_code == 403
    assert client.delete(f"/v1/chats/{cid}").status_code == 403
    _as(editor)
    assert client.patch(f"/v1/chats/{cid}", json={"title": "e"}).status_code == 200
    assert client.delete(f"/v1/chats/{cid}").status_code == 200


def test_shared_only_pool_lists_and_searches_for_members_only(temp_db, _as):
    """The shared history's list and search answer the agent's members;
    anyone else gets 403, never the pool's rows or a content-search hit."""
    agent_store.create_agent("so-list", "SO", collaborative=False, default_scope="agent")
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "agent::so-list", "so-list")
    task_store.add_chat_message(cid, "user", "zebrafinance numbers")
    outsider = _user("user-out", agent_role="editor", agents=(AGENT,))
    member = _user("user-in", agent_role="viewer", agents=("so-list",))
    _as(outsider)
    assert client.get("/v1/chats", params={"agent": "so-list"}).status_code == 403
    assert client.get("/v1/chats/search",
                      params={"agent": "so-list", "q": "zebrafinance"}).status_code == 403
    _as(member)
    listed = client.get("/v1/chats", params={"agent": "so-list"})
    assert listed.status_code == 200 and [c["id"] for c in listed.json()["chats"]] == [cid]
    found = client.get("/v1/chats/search", params={"agent": "so-list", "q": "zebrafinance"})
    assert found.status_code == 200 and found.json()


# ---------------------------------------------------------------------------
# Delete: the live-run 409 guard + history-only semantics
# ---------------------------------------------------------------------------

def test_delete_blocked_while_run_live(temp_db, _as):
    cid, run_id = _mk_task_chat(created_by="user-ed", status="running")
    _as(MANAGER)
    assert client.delete(f"/v1/chats/{cid}").status_code == 409
    set_status(run_id, status="completed")
    assert client.delete(f"/v1/chats/{cid}").status_code == 200
    # History-only: the run row survives for the admin audit pages.
    assert task_store.get_run(run_id) is not None
    assert task_store.get_chat(cid) is None


def test_delete_sees_pending_run_behind_completed_latest(temp_db, _as):
    # Multi-run worker chat: completed run (started) + PENDING run (no
    # started_at — sorts LAST on the latest-run ordering). The EXISTS guard
    # must still find it.
    cid, _ = _mk_task_chat(chat_id=str(uuid.uuid4()), created_by="user-ed")
    pending = f"run-{uuid.uuid4().hex[:12]}"
    task_store.create_run(pending, "t-next", AGENT, "delegate", None, "next round",
                          scope="agent", created_by="user-ed")
    set_status(pending, status="pending", chat_id=cid)
    _as(MANAGER)
    assert client.delete(f"/v1/chats/{cid}").status_code == 409


# ---------------------------------------------------------------------------
# Rename: sanitization + broadcast + echo
# ---------------------------------------------------------------------------

def test_title_sanitization(temp_db, _as, monkeypatch):
    from services.notifications import notification_manager
    calls = []
    monkeypatch.setattr(notification_manager, "broadcast_chat_title",
                        lambda *a, **k: calls.append((a, k)))
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    _as(EDITOR)
    # Bidi override + zero-width stripped; inner newline collapses to a space.
    r = client.patch(f"/v1/chats/{cid}",
                     json={"title": "safe\u202etitle\u200b one\ntwo"})
    assert r.status_code == 200
    assert r.json()["title"] == "safetitle one two"
    assert task_store.get_chat(cid)["title"] == "safetitle one two"
    assert len(calls) == 1  # fan-out fired with the sanitized title
    assert calls[0][0][2] == "safetitle one two"
    # Invisible-only → 400 (never an empty title row).
    assert client.patch(f"/v1/chats/{cid}",
                        json={"title": "\u200b\u202e  "}).status_code == 400
    # 160-codepoint clip.
    r = client.patch(f"/v1/chats/{cid}", json={"title": "x" * 500})
    assert len(r.json()["title"]) == 160


def test_rename_blocks_llm_upgrade(temp_db, _as):
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    _as(EDITOR)
    client.patch(f"/v1/chats/{cid}", json={"title": "Human title"})
    claimed, _ = task_store.claim_title_generation(cid)
    assert claimed is False  # title_generated stamped by the rename


# ---------------------------------------------------------------------------
# Listing + search flags — must judge exactly what the endpoints enforce
# ---------------------------------------------------------------------------

def _mk_named_task_chat(*, task_creator="user-ed", run_creator=None):
    task_id = f"t-{uuid.uuid4().hex[:8]}"
    task_store.create_dynamic_task(
        task_id, AGENT, "Nightly report", "do thing", "cli",
        "scheduled", "0 9 * * *", None, 1, 600,
        task_creator, None, None, None, None, False,
        scope="agent",
    )
    cid, run_id = _mk_task_chat(created_by=run_creator or task_creator,
                                task_id=task_id)
    return cid, task_id


def test_task_listing_flags_per_role(temp_db, _as):
    cid_own, _ = _mk_named_task_chat(task_creator="user-ed")
    cid_other, _ = _mk_named_task_chat(task_creator="user-ed2",
                                       run_creator="user-ed2")
    _as(EDITOR)
    rows = {c["id"]: c for c in
            client.get(f"/v1/chats?agent={AGENT}&kind=tasks").json()["chats"]}
    assert rows[cid_own]["can_rename"] is True
    assert rows[cid_own]["can_delete"] is True
    assert rows[cid_other]["can_rename"] is False
    assert rows[cid_other]["can_delete"] is False
    _as(MANAGER)
    rows = {c["id"]: c for c in
            client.get(f"/v1/chats?agent={AGENT}&kind=tasks").json()["chats"]}
    assert rows[cid_other]["can_rename"] is True
    assert rows[cid_other]["can_delete"] is True
    _as(VIEWER)
    rows = {c["id"]: c for c in
            client.get(f"/v1/chats?agent={AGENT}&kind=tasks").json()["chats"]}
    assert all(not r["can_rename"] and not r["can_delete"] for r in rows.values())


def test_a_transferred_task_s_runs_are_renamed_as_they_are_deleted(temp_db, _as):
    # The definition is the editor's (an offboarding transfer), its runs carry
    # the prompt's author: a task row's Rename edits the run's chat, so it
    # follows the run as Delete does and as PATCH /v1/chats answers.
    cid, _ = _mk_named_task_chat(task_creator="user-ed", run_creator="user-ed2")
    _as(EDITOR)
    rows = {c["id"]: c for c in
            client.get(f"/v1/chats?agent={AGENT}&kind=tasks").json()["chats"]}
    assert rows[cid]["can_rename"] is False
    assert rows[cid]["can_rename"] == rows[cid]["can_delete"]
    assert client.patch(f"/v1/chats/{cid}", json={"title": "x"}).status_code == 403


def test_search_carries_flags(temp_db, _as):
    _mk_named_task_chat(task_creator="user-ed")
    _as(EDITOR)
    rows = client.get(
        f"/v1/chats/search?q=backups&agent={AGENT}&kind=tasks").json()["chats"]
    assert rows and all("can_rename" in r and "can_delete" in r for r in rows)
    # Chat-mode search too (plain per-user history).
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    task_store.add_chat_message(cid, "user", "findme in search")
    rows = client.get(
        f"/v1/chats/search?q=findme&agent={AGENT}").json()["chats"]
    assert rows and rows[0]["can_rename"] is True


def test_chat_listing_flags_owner(temp_db, _as):
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    _as(EDITOR)
    rows = {c["id"]: c for c in
            client.get(f"/v1/chats?agent={AGENT}").json()["chats"]}
    assert rows[cid]["can_rename"] is True and rows[cid]["can_delete"] is True


# ---------------------------------------------------------------------------
# Definition rename → live run chats re-label everywhere
# ---------------------------------------------------------------------------

def test_definition_rename_broadcasts_live_run_chats(temp_db, _as, monkeypatch):
    from services.notifications import notification_manager
    calls = []
    monkeypatch.setattr(notification_manager, "broadcast_chat_title",
                        lambda *a, **k: calls.append(a))
    # The tasks API re-derives roles from the DB (unlike the chats API's
    # UserContext-only gate) — the acting editor needs real rows.
    task_store.upsert_user("user-ed", "user-ed@test.com", "user-ed", "member")
    task_store.add_user_agent("user-ed", AGENT, "editor", "user-root")
    cid, task_id = _mk_named_task_chat(task_creator="user-ed")
    # A live run of the task; the completed one from the fixture must NOT
    # broadcast (idle rows refresh on the next poll).
    live = f"run-{uuid.uuid4().hex[:12]}"
    live_cid = f"task-{live}"
    task_store.create_chat(live_cid, f"task::{AGENT}", AGENT)
    task_store.create_run(live, task_id, AGENT, "schedule", None, "p",
                          scope="agent", created_by="user-ed")
    set_status(live, status="running", chat_id=live_cid,
               started_at="2026-07-12T01:00:00+00:00")
    # A second live run whose chat has its own title (generated or renamed):
    # its rows lead with that title, so the task's new name is not sent to it.
    titled = f"run-{uuid.uuid4().hex[:12]}"
    titled_cid = f"task-{titled}"
    task_store.create_chat(titled_cid, f"task::{AGENT}", AGENT)
    task_store.update_chat(titled_cid, title="📦 Backup sweep", title_generated=True)
    task_store.create_run(titled, task_id, AGENT, "schedule", None, "p",
                          scope="agent", created_by="user-ed")
    set_status(titled, status="running", chat_id=titled_cid,
               started_at="2026-07-12T01:00:00+00:00")
    _as(EDITOR)
    r = client.patch(f"/v1/tasks/{task_id}", json={"name": "Renamed nightly"})
    assert r.status_code == 200, r.text
    assert [c[1] for c in calls] == [live_cid]
    assert calls[0][2] == "Renamed nightly"


# ---------------------------------------------------------------------------
# Off the loop: listing, search, rename, delete, create, dismiss-preview
# ---------------------------------------------------------------------------

import asyncio


def _record_title_broadcasts(monkeypatch) -> list:
    from services.notifications import notification_manager
    calls: list = []
    monkeypatch.setattr(notification_manager, "broadcast_chat_title",
                        lambda *a, **k: calls.append((a, k)))
    return calls


def test_chat_listing_and_search_run_off_the_loop(temp_db, loop_db_guard):
    """The sidebar list and search, flags included, are one executor
    job each; nothing reads the store on the loop thread."""
    from api.agents import chats as api
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    task_store.add_chat_message(cid, "user", "findme off the loop")
    worker, _ = _mk_task_chat(chat_id=str(uuid.uuid4()), created_by="user-ed")

    async def scenario():
        with loop_db_guard.active():
            listed = await api.list_chats(agent=AGENT, kind="chats", limit=50, user=EDITOR)
            found = await api.search_chats(q="findme", agent=AGENT, kind="chats",
                                           limit=20, user=EDITOR)
        # Both answers are encoded inside the job: pre-built JSON bodies.
        return json.loads(listed.body)["chats"], json.loads(found.body)["chats"]

    listed, found = asyncio.run(scenario())
    rows = {r["id"]: r for r in listed}
    assert rows[cid]["can_rename"] is True and rows[cid]["can_delete"] is True
    assert rows[cid]["can_share"] is True
    # Task chats never list in chat mode, delegate workers included.
    assert worker not in rows
    assert [r["id"] for r in found] == [cid] and found[0]["can_rename"] is True


def test_rename_lands_through_the_chat_writer_off_the_loop(temp_db, loop_db_guard, monkeypatch):
    """L2 item 6: the rename's checks run as one executor job and its row
    write (with the search-row rebuild) rides the chat's writer lane; the
    response waits for the row, so the sidebar search finds the new title."""
    from api.agents import chats as api
    from core.events import chat_writer
    calls = _record_title_broadcasts(monkeypatch)
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    task_store.add_chat_message(cid, "user", "first message")

    async def scenario():
        with loop_db_guard.active():
            res = await api.update_chat(cid, req=api.UpdateChatRequest(title="Zebra plan"),
                                        user=EDITOR)
        assert await chat_writer.drain(cid, timeout=5)
        return res

    res = asyncio.run(scenario())
    assert res == {"status": "ok", "title": "Zebra plan"}
    row = task_store.get_chat(cid)
    assert row["title"] == "Zebra plan" and row["title_generated"] is True
    assert [r["id"] for r in task_store.search_chats("user-ed", AGENT, "zebra")] == [cid]
    assert calls and calls[0][0][2] == "Zebra plan"


def test_rename_refusals_come_from_the_job(temp_db, monkeypatch):
    from fastapi import HTTPException

    from api.agents import chats as api
    _record_title_broadcasts(monkeypatch)
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)

    async def scenario():
        codes = []
        for who, target, title in ((EDITOR, "nope", "x"), (EDITOR2, cid, "x"),
                                   (EDITOR, cid, "\u200b")):
            with pytest.raises(HTTPException) as exc:
                await api.update_chat(target, req=api.UpdateChatRequest(title=title), user=who)
            codes.append(exc.value.status_code)
        return codes

    assert asyncio.run(scenario()) == [404, 403, 400]
    assert task_store.get_chat(cid)["title"] in ("", None)


def test_create_delete_and_dismiss_run_off_the_loop(temp_db, loop_db_guard):
    """L1 item 8: the chats.py writes (INSERT, DELETE, the preview UPDATE)
    and the checks in front of them run on the executor."""
    from api.agents import chats as api

    async def scenario():
        with loop_db_guard.active():
            created = await api.create_chat(
                req=api.CreateChatRequest(agent=AGENT, permission_mode="default"),
                user=EDITOR)
            cid = created["chat"]["id"]
            dismissed = await api.dismiss_preview(cid, "file-1", snapshot_id=None,
                                                  message_id=None, user=EDITOR)
            deleted = await api.delete_chat(cid, user=EDITOR)
        return cid, created["chat"]["user_sub"], dismissed, deleted

    cid, owner, dismissed, deleted = asyncio.run(scenario())
    assert owner == "user-ed"
    assert dismissed == {"status": "ok", "dismissed": 0}
    assert deleted == {"status": "ok"}
    assert task_store.get_chat(cid) is None


def _pin_ledger(monkeypatch):
    """A deterministic admission ledger (the test_concurrency fixture's
    shape): plenty of RAM, no caps, a fresh condition for this loop."""
    import config
    import core.concurrency as C
    monkeypatch.setattr(config, "MAX_SESSIONS_PER_USER", 0)
    monkeypatch.setattr(config, "OTODOCK_MAX_LOCAL_SESSIONS", 0)
    monkeypatch.setattr(C, "_live_available_mb", lambda: 100_000)
    for name in ("_sessions", "_session_est", "_session_added_at", "_session_owner", "_line"):
        getattr(C, name).clear()
    C._reserved_mb = 0
    C._parked_tasks = 0
    C._live_cache = None
    C._budget_mb = 50_000
    C._floor_mb = 300
    C._total_mb = 80_000
    return C


def test_delete_closes_the_chats_live_terminal(temp_db, monkeypatch):
    """The L1 walk finding: deleting a chat ends its interactive session at
    once. The fake session releases its ledger reservation the way
    ``InteractiveSession.close`` does, so the count a person is held to
    drops with the chat; its queued prompts are dropped, never handed back."""
    from api.agents import chats as api
    from core.session import interactive_session
    C = _pin_ledger(monkeypatch)
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    sid = "sess-" + uuid.uuid4().hex[:8]
    task_store.update_chat(cid, session_id=sid)
    closed: list[str] = []

    class FakeTerminal:
        session_id = sid
        chat_id = cid
        alive = True
        target = None
        created_at = 1.0
        _prompt_queue = [{"text": "queued"}]

        async def close(self, *, reason="closed"):
            closed.append(reason)
            self.alive = False
            C.release_chat_slot(self.session_id)
            interactive_session._sessions.pop(self.session_id, None)

    fake = FakeTerminal()
    monkeypatch.setitem(interactive_session._sessions, sid, fake)

    async def scenario():
        C._cond = asyncio.Condition()
        assert await C.acquire_chat_slot(sid, user_sub="user-ed")
        assert sid in C._sessions
        res = await api.delete_chat(cid, user=EDITOR)
        return res, sid in C._sessions

    res, still_held = asyncio.run(scenario())
    assert res == {"status": "ok"}
    assert closed == ["chat_deleted"]
    assert fake._prompt_queue == []
    assert still_held is False
    assert sid not in interactive_session._sessions
    assert task_store.get_chat(cid) is None


def test_delete_still_closes_a_pooled_session_through_its_layer(temp_db, monkeypatch):
    from api.agents import chats as api
    from core.session import session_manager
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    sid = "sess-" + uuid.uuid4().hex[:8]
    task_store.update_chat(cid, session_id=sid)
    closed: list[str] = []

    class FakeLayer:
        async def close_session(self, session_id):
            closed.append(session_id)

    layer = FakeLayer()
    monkeypatch.setattr(session_manager, "find_layer_for_session",
                        lambda s: layer if s == sid else None)
    assert asyncio.run(api.delete_chat(cid, user=EDITOR)) == {"status": "ok"}
    assert closed == [sid]
    assert task_store.get_chat(cid) is None


def _rebinding_delete(monkeypatch, cid, late_sid):
    """The chat's row bound to another session after the route read it (a
    warm-up's bind landing late): recorded closes per session id."""
    from core.session import session_manager
    from services.agents import chat_removal
    closed: list[str] = []

    class FakeLayer:
        async def close_session(self, session_id):
            closed.append(session_id)

    layer = FakeLayer()
    monkeypatch.setattr(session_manager, "find_layer_for_session", lambda s: layer)
    real, rebound = chat_removal._close_live, []

    async def rebind_then_close(chat):
        if not rebound:
            rebound.append(task_store.update_chat(chat["id"], session_id=late_sid))
        await real(chat)
    monkeypatch.setattr(chat_removal, "_close_live", rebind_then_close)
    return closed


def test_delete_closes_a_session_bound_after_the_route_read_the_row(temp_db, monkeypatch):
    from api.agents import chats as api
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    task_store.update_chat(cid, session_id="sess-first")
    closed = _rebinding_delete(monkeypatch, cid, "sess-late")
    assert asyncio.run(api.delete_chat(cid, user=EDITOR)) == {"status": "ok"}
    assert closed == ["sess-first", "sess-late"]
    assert task_store.get_chat(cid) is None


def test_delete_closes_a_session_bound_while_its_own_statement_ran(temp_db, monkeypatch):
    """A bind that lands between the delete's own read and its row delete
    (a start that does not ride the chat's lane): the session the delete
    took the row away from is the one closed."""
    from api.agents import chats as api
    from storage.chat import db_chats
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    task_store.update_chat(cid, session_id="sess-first")
    closed = _rebinding_delete(monkeypatch, cid, "sess-first")
    real = db_chats.get_cache_owned_media_for_chat

    def bind_late(chat_id):
        task_store.update_chat(chat_id, session_id="sess-late")
        return real(chat_id)
    monkeypatch.setattr(db_chats, "get_cache_owned_media_for_chat", bind_late)
    assert asyncio.run(api.delete_chat(cid, user=EDITOR)) == {"status": "ok"}
    assert closed == ["sess-first", "sess-late"]
    assert task_store.get_chat(cid) is None


def test_a_sweep_that_keeps_the_chat_closes_no_session_bound_late(temp_db, monkeypatch):
    """The retention sweep keeps a chat a session was bound to meanwhile:
    that live session is the chat's and stays."""
    from services.agents import chat_removal
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    task_store.update_chat(cid, session_id="sess-first")
    closed = _rebinding_delete(monkeypatch, cid, "sess-late")
    monkeypatch.setattr(task_store, "delete_chat_bound", lambda *a, **k: (False, "", []))
    chat = task_store.get_chat(cid)
    kept = not asyncio.run(chat_removal.remove_chat(chat, untouched_before="2000-01-01T00:00:00+00:00"))
    assert kept and "sess-late" not in closed


def test_a_wake_starts_nothing_on_a_chat_being_deleted():
    from core.events import input_queue
    from services.scheduler import wake_session
    cid = "chat-" + uuid.uuid4().hex[:8]

    async def scenario():
        assert wake_session._wake_superseded("", cid) is False
        input_queue.mark_deleting(cid)
        try:
            assert wake_session._wake_superseded("", cid) is True
        finally:
            input_queue.unmark_deleting(cid, landed=False)
    asyncio.run(scenario())


def test_delete_goes_on_once_a_one_shot_turn_has_its_pump(temp_db, monkeypatch):
    """A continued turn after a restart is a one-shot whose plan review may
    wait on a person: once its pump is on the chat its session is in its
    layer, so the delete ends the pump and closes the session (the review is
    denied with it) instead of answering "still starting"."""
    from api.agents import chats as api
    from core.events.stream_pump import _active_pumps
    from core.session import session_delivery, session_manager
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    task_store.update_chat(cid, session_id="sess-oneshot")
    closed: list[str] = []
    ended: list[str] = []

    class FakeLayer:
        async def close_session(self, session_id):
            closed.append(session_id)

    class FakePump:
        is_done = False
        source_type = "chat"

        async def end_for_delete(self):
            ended.append(cid)
            self.is_done = True

    layer = FakeLayer()
    monkeypatch.setattr(session_manager, "find_layer_for_session", lambda s: layer)
    monkeypatch.setitem(_active_pumps, cid, FakePump())

    async def scenario():
        monkeypatch.setitem(session_delivery._oneshot_inflight, cid, asyncio.Event())
        return await api.delete_chat(cid, user=EDITOR)

    assert asyncio.run(scenario()) == {"status": "ok"}
    assert ended == [cid] and closed == ["sess-oneshot"]
    assert task_store.get_chat(cid) is None


def test_delete_waits_for_a_chat_that_is_still_starting(temp_db, monkeypatch):
    """A warming session is registered nowhere a close can reach, so the
    delete refuses with its own sentence until the session exists; the row
    stays. The same for a one-shot wake in flight."""
    from fastapi import HTTPException

    from api.agents import chats as api
    from core.session import session_delivery, warmup_registry
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    monkeypatch.setitem(warmup_registry._inflight, cid,
                        warmup_registry.InflightWarmup(chat_id=cid, user_sub="user-ed",
                                                       agent=AGENT))

    async def scenario():
        with pytest.raises(HTTPException) as exc:
            await api.delete_chat(cid, user=EDITOR)
        warmup_registry._inflight.pop(cid, None)
        monkeypatch.setitem(session_delivery._oneshot_inflight, cid, asyncio.Event())
        with pytest.raises(HTTPException) as exc2:
            await api.delete_chat(cid, user=EDITOR)
        session_delivery._oneshot_inflight.pop(cid, None)
        return exc.value, exc2.value

    first, second = asyncio.run(scenario())
    assert first.status_code == 409 and "still starting" in first.detail
    assert second.status_code == 409 and second.detail == first.detail
    assert task_store.get_chat(cid) is not None


def test_delete_waits_for_a_first_turn_still_enqueued(temp_db):
    """The hold (the spawn done, the first turn enqueued and not started)
    counts as starting too: the kick would run on a deleted chat."""
    from fastapi import HTTPException

    from api.agents import chats as api
    from core.events import input_queue
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    input_queue.hold_first_turn(cid, "")
    try:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(api.delete_chat(cid, user=EDITOR))
    finally:
        input_queue.first_turn_started(cid)
    assert exc.value.status_code == 409 and "still starting" in exc.value.detail
    assert task_store.get_chat(cid) is not None


@pytest.mark.parametrize("pump_state, refused", [
    ("meeting running", True),
    ("meeting ended", False),      # a meeting that ended a second earlier: a done pump
    ("chat turn running", False),  # a person's own turn: the delete ends it, as before
])
def test_delete_refuses_while_a_meeting_runs_on_the_chat(temp_db, monkeypatch, pump_state, refused):
    """A meeting runs on its parent chat's pump: a delete under it would end
    the meeting mid-round, so it is refused until the meeting stops."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from api.agents import chats as api
    from core.events.stream_pump import _active_pumps
    from core.session import session_kind
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    ended = []

    async def _end_for_delete():
        ended.append(cid)

    pump = SimpleNamespace(
        is_done=pump_state == "meeting ended",
        source_type=(session_kind.DASHBOARD.source_type if pump_state == "chat turn running"
                     else session_kind.MEETING.source_type),
        end_for_delete=_end_for_delete)
    monkeypatch.setitem(_active_pumps, cid, pump)
    if refused:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(api.delete_chat(cid, user=EDITOR))
        assert exc.value.status_code == 409
        assert exc.value.detail == "A meeting is running on this chat. Stop it first, then delete the chat."
        assert task_store.get_chat(cid) is not None and ended == []
    else:
        assert asyncio.run(api.delete_chat(cid, user=EDITOR)) == {"status": "ok"}
        assert task_store.get_chat(cid) is None


def test_delete_lands_behind_the_chats_queued_writer_job(temp_db, caplog):
    """The row delete rides the chat's writer lane: a row job queued before
    it lands first, so nothing fails on the vanished row."""
    import logging
    import time

    from api.agents import chats as api
    from core.events import chat_writer
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)

    def slow_row():
        time.sleep(0.2)
        return task_store.add_chat_message(cid, "assistant", "landed first")

    async def scenario():
        fut = chat_writer.submit(cid, slow_row, label="slow")
        res = await api.delete_chat(cid, user=EDITOR)
        return await fut, res

    with caplog.at_level(logging.WARNING, logger="otodock.chat-writer"):
        row_id, res = asyncio.run(scenario())
    assert row_id > 0 and res == {"status": "ok"}
    assert task_store.get_chat(cid) is None
    assert "failed" not in caplog.text


def test_a_failed_delete_lifts_the_mark_and_reloads_the_queue(temp_db, monkeypatch):
    """A delete that fails past the mark leaves the chat usable: the mark is
    lifted and the queue object forgotten, so the next touch reloads the
    rows the cascade never took."""
    from api.agents import chats as api
    from core.events import input_queue
    from core.events.common_events import TurnInput
    from services.agents import chat_removal
    monkeypatch.setattr(drain, "_stopping", False)
    monkeypatch.setattr(input_queue, "VIEWER_GRACE_S", 0.0)

    async def _boom(chat):
        raise RuntimeError("the session's layer is gone")
    monkeypatch.setattr(chat_removal, "_close_live", _boom)
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)

    async def scenario():
        q = await input_queue.loaded(cid)
        await q.add("q-1", "user-ed", TurnInput("waiting"))
        with pytest.raises(RuntimeError):
            await api.delete_chat(cid, user=EDITOR)
        await asyncio.sleep(0.05)
        reloaded = await input_queue.loaded(cid)
        return reloaded is not q, [qi.queue_id for qi in reloaded.items]

    fresh, ids = asyncio.run(scenario())
    assert not input_queue.deleting(cid)
    assert fresh and ids == ["q-1"]
    assert task_store.get_chat(cid) is not None


def test_a_landed_delete_keeps_the_mark_a_while(temp_db):
    import time

    from api.agents import chats as api
    from core.events import input_queue
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ed", AGENT)
    input_queue._deleting["c-lapsed"] = time.monotonic() - 1.0
    assert asyncio.run(api.delete_chat(cid, user=EDITOR)) == {"status": "ok"}
    try:
        assert input_queue.deleting(cid)
        assert 0 < input_queue._deleting[cid] - time.monotonic() <= input_queue.DELETED_LINGER_S
        # A landed delete prunes the marks that lapsed (nothing asks again).
        assert "c-lapsed" not in input_queue._deleting
    finally:
        input_queue._deleting.pop(cid, None)


def test_a_new_shared_only_chat_carries_no_pick_below_the_editor_tier(temp_db, _as):
    """On creation, a Shared-only chat runs as the
    agent, so a caller below the editor tier never leaves a permission mode
    of its own on the shared row; an editor's pick stays."""
    agent_store.create_agent("so-new", "SO", collaborative=False, default_scope="agent")
    contributor = _user("user-c3", agent_role="contributor", agents=("so-new",))
    editor = _user("user-e3", agent_role="editor", agents=("so-new",))
    _as(contributor)
    r = client.post("/v1/chats", json={"agent": "so-new", "permission_mode": "dontAsk"})
    assert r.status_code == 200, r.text
    assert task_store.get_chat(r.json()["chat"]["id"])["permission_mode"] == "ask"
    _as(editor)
    r = client.post("/v1/chats", json={"agent": "so-new", "permission_mode": "autoReview"})
    assert task_store.get_chat(r.json()["chat"]["id"])["permission_mode"] == "autoReview"


@pytest.mark.parametrize("shared_only", [True, False], ids=["shared-only", "shared-chat"])
def test_a_shared_chat_is_deleted_during_a_turn_by_its_person_or_a_manager(temp_db, monkeypatch,
                                                                         shared_only):
    """Deleting a shared chat ends its running turn: another person is
    refused with whose turn it is, the turn's person and a manager pass."""
    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException

    from api.agents import chats as api
    from auth.path_policy import SecurityContext
    from core.events.stream_pump import _active_pumps
    from core.session import session_state
    from core.session.visibility import shared_chat_owner
    from services.agents import chat_removal
    slug = f"agent-mut-shared-{shared_only}"
    agent_store.create_agent(slug, "Shared Mut", default_scope="agent" if shared_only else "user",
                             collaborative=not shared_only)
    task_store.upsert_user("user-ed", "user-ed@test.com", "Edith", "member")
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE users SET username='edith' WHERE sub='user-ed'")
        conn.commit()
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, shared_chat_owner(slug), slug)
    task_store.update_chat(cid, session_id="s-del")
    session_state.set_session_mode("s-del", "default")
    session_state.set_session_security("s-del", SecurityContext(
        role="editor", username="edith", agent=slug, is_admin_agent=False))
    _active_pumps[cid] = SimpleNamespace(is_done=False, session_id="s-del", chat_id=cid,
                                         source_type="chat", convener=None)
    removed: list[str] = []

    async def _remove(chat):
        removed.append(chat["id"])
    monkeypatch.setattr(chat_removal, "remove_chat", _remove)
    other = _user("user-ed2", agent_role="editor", agents=(slug,))
    manager = _user("user-mgr", agent_role="manager", agents=(slug,))
    try:
        with pytest.raises(HTTPException) as refused:
            asyncio.run(api.delete_chat(cid, user=other))
        assert refused.value.status_code == 409
        assert refused.value.detail == ("Edith is working in this chat. "
                                        "You can delete the chat when the agent has finished.")
        assert removed == []
        assert asyncio.run(api.delete_chat(cid, user=manager)) == {"status": "ok"}
        assert removed == [cid]
    finally:
        _active_pumps.pop(cid, None)

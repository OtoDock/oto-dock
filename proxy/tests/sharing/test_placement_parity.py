"""The one answer to "is app X in agent Y, for person Z" (question 6's
owner): ``share_store.placement_for`` places an app exactly when
``placements_for_agent`` lists it, in every case a placement can stand in,
on real rows. And the app's own frames reach the agents it is placed in,
while its working file's frames stay in its home."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from storage import database as task_store
from storage.sharing import share_store

HOME = "parity-home"
B = "parity-b"
OTHER = "parity-other"
SOLO = "parity-solo"
OWNER = "parity-owner"
PERSON = "parity-person"
AGENTS = (HOME, B, OTHER, SOLO)
OUTSIDE = "parity-outside"


@pytest.fixture(autouse=True)
def _rows():
    from storage.agents import agent_store
    for slug in AGENTS:
        agent_store.create_agent(slug, slug.title(), created_by=OWNER)
    agent_store.update_agent(SOLO, collaborative=False, default_scope="agent")
    for sub in (OWNER, PERSON, OUTSIDE):
        task_store.upsert_user(sub, f"{sub}@test.com", sub, "member")
    task_store.add_user_agent(OUTSIDE, OTHER, "editor", "test")
    for slug in AGENTS:
        task_store.add_user_agent(OWNER, slug, "manager", "test")
    task_store.add_user_agent(PERSON, B, "viewer", "test")
    task_store.add_user_agent(PERSON, SOLO, "editor", "test")
    yield


def _drop(sub: str, agent: str) -> None:
    """The membership row alone, with no cascade: the person lost the agent."""
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("DELETE FROM user_agents WHERE sub = %s AND agent = %s", (sub, agent))
        conn.commit()


def _username(sub: str) -> str:
    return task_store.get_username_by_sub(sub) or ""


def _shared(slug: str = "board") -> dict:
    return task_store.upsert_app(HOME, "", None, slug, title=slug.title(),
                                 rel_path=f"workspace/apps/{slug}.html")


def _personal(slug: str = "mine") -> dict:
    name = _username(OWNER)
    return task_store.upsert_app(HOME, name, OWNER, slug, title=slug.title(),
                                 rel_path=f"users/{name}/workspace/apps/{slug}.html")


def _share(app: dict, kind: str, **who) -> dict:
    return share_store.create_internal_share(
        target_kind="app", target_id=app["id"], created_by=OWNER, grantee_kind=kind,
        decision=share_store.ACCEPTED, decided_by=OWNER, **who)


def _parity(app: dict) -> dict[tuple[str, str], bool]:
    """Every agent, with and without the person: the two readers agree, and
    the answer each gives."""
    seen = {}
    for agent in AGENTS:
        for person in (None, PERSON):
            listed = any(r["id"] == app["id"] for r in share_store.placements_for_agent(agent, person))
            placed = share_store.placement_for(app["id"], agent, person) is not None
            assert listed == placed, (agent, person, listed, placed)
            seen[(agent, person or "")] = placed
    return seen


def _placed_in(app: dict) -> set[tuple[str, str]]:
    return {k for k, v in _parity(app).items() if v}


def test_an_agent_share_places_the_app_in_that_agent_alone():
    app = _shared()
    _share(app, share_store.AGENT, grantee_agent=B)
    assert _placed_in(app) == {(B, ""), (B, PERSON)}


def test_a_department_share_follows_the_department_the_agent_is_in_now():
    from services.departments import edge_compiler
    from storage.agents import agent_store, db_departments
    app = _shared()
    dept = db_departments.create_department("Ops", OWNER, level_names=["Head"])
    level = dept["levels"][0]["id"]
    agent_store.update_agent(B, department_id=dept["id"], department_level_id=level)
    edge_compiler.recompile()
    _share(app, share_store.DEPARTMENT, grantee_department=dept["id"])
    assert _placed_in(app) == {(B, ""), (B, PERSON)}
    agent_store.update_agent(B, department_id="", department_level_id="")
    edge_compiler.recompile()
    assert _placed_in(app) == set()


def test_a_person_s_own_placement_stands_while_they_hold_the_agent():
    app = _shared()
    share = _share(app, share_store.PERSON, grantee_sub=PERSON)
    share_store.set_decision(share["id"], share_store.ACCEPTED, PERSON, placed_agent=B)
    assert _placed_in(app) == {(B, PERSON)}
    _drop(PERSON, B)
    assert _placed_in(app) == set()


def test_a_person_placement_in_a_shared_only_agent_is_seen_with_that_person_alone():
    app = _shared()
    share = _share(app, share_store.PERSON, grantee_sub=PERSON)
    share_store.set_decision(share["id"], share_store.ACCEPTED, PERSON, placed_agent=SOLO)
    assert _placed_in(app) == {(SOLO, PERSON)}


def test_a_dormant_personal_app_is_placed_nowhere():
    app = _personal()
    _share(app, share_store.AGENT, grantee_agent=B)
    assert _placed_in(app) == {(B, ""), (B, PERSON)}
    _drop(OWNER, HOME)
    assert _placed_in(app) == set()


def test_a_soft_unpinned_app_is_placed_nowhere():
    app = _shared()
    _share(app, share_store.AGENT, grantee_agent=B)
    task_store.set_app_hidden(app["id"], True)
    assert _placed_in(app) == set()


@pytest.mark.parametrize("how", ["paused", "expired", "revoked", "pending"])
def test_a_share_that_does_not_stand_places_nothing(how):
    app = _shared()
    share = share_store.create_internal_share(
        target_kind="app", target_id=app["id"], created_by=OWNER, grantee_kind=share_store.AGENT,
        grantee_agent=B,
        decision=share_store.PENDING if how == "pending" else share_store.ACCEPTED,
        decided_by=None if how == "pending" else OWNER,
        expires_at=((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
                    if how == "expired" else None))
    if how == "paused":
        share_store.set_share_state(share["id"], "suspended")
    if how == "revoked":
        share_store.revoke_share(share["id"])
    assert _placed_in(app) == set()


def test_a_hidden_placement_is_still_placed_and_listed_as_hidden():
    app = _shared()
    _share(app, share_store.AGENT, grantee_agent=B)
    share_store.set_placement_hidden(app["id"], B, PERSON, True)
    assert _placed_in(app) == {(B, ""), (B, PERSON)}
    [row] = [r for r in share_store.placements_for_agent(B, PERSON) if r["id"] == app["id"]]
    assert row["hidden_for_me"] is True


@pytest.mark.asyncio
async def test_a_deploy_s_frame_reaches_the_agents_it_is_placed_in_and_its_file_frame_stays_home(monkeypatch):
    from services.apps import audience
    from services.notifications import (
        audience as notification_audience,
        notification_manager,
    )
    app = _shared()
    share = _share(app, share_store.AGENT, grantee_agent=B)
    told: list[str] = []
    files: list[tuple] = []
    monkeypatch.setattr(notification_manager, "push_live", lambda sub, frame: told.append(sub) or 1)

    async def _file(agent, rel_path, **kw):
        files.append((agent, rel_path))
    monkeypatch.setattr(notification_manager, "broadcast_file_updated", _file)

    def _reach() -> set[str]:
        audience._cache.clear()
        told.clear()
        return told

    _reach()
    await audience.announce_deploy(app, 2)
    assert PERSON in told and OUTSIDE not in told
    # The working file's frame names a home path: it goes to the home's people.
    assert files == [(HOME, app["rel_path"])]
    assert PERSON not in notification_audience.resolve_targets("agent", HOME)
    # A paused share's agent hears nothing of the app.
    share_store.set_share_state(share["id"], "suspended")
    _reach()
    await audience.announce_deploy(app, 3)
    assert PERSON not in told and OWNER in told


def test_the_open_hook_reads_placements_as_the_other_doors_do():
    """A person's own placement in a Shared-only agent: a chat of that person
    that mounts their scope finds it, a Shared-only chat does not."""
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from app import app
    from auth.path_policy import SecurityContext
    from core.session import session_state
    app_row = _shared()
    share = _share(app_row, share_store.PERSON, grantee_sub=PERSON)
    share_store.set_decision(share["id"], share_store.ACCEPTED, PERSON, placed_agent=SOLO)
    client = TestClient(app)
    seen = {}
    for scope in ("user", "agent"):
        sid = f"sess-open-{scope}"
        session_state.set_session_security(sid, SecurityContext(
            role="editor", username=_username(PERSON), agent=SOLO, is_admin_agent=False, session_scope=scope))
        try:
            with patch("api.hooks.pins.verify_session_match_async"):
                r = client.post("/v1/hooks/apps/open", json={"session_id": sid, "slug": "board"},
                                headers={"Authorization": "Bearer dummy"})
        finally:
            session_state._session_security.pop(sid, None)
        seen[scope] = r.status_code
    assert seen == {"user": 200, "agent": 404}


def test_the_open_hook_reads_the_person_s_hide_of_a_team_placement_in_every_chat():
    """A team's placement the person hid for themselves in that agent: a chat
    that mounts their scope and a Shared-only chat of theirs both answer
    that it is hidden, as the list hook reads the hide."""
    from unittest.mock import AsyncMock, patch

    from fastapi.testclient import TestClient

    from app import app
    from auth.path_policy import SecurityContext
    from core.session import session_state
    app_row = _shared()
    _share(app_row, share_store.AGENT, grantee_agent=SOLO)
    share_store.set_placement_hidden(app_row["id"], SOLO, PERSON, True)
    client = TestClient(app)
    seen = {}
    for scope in ("user", "agent"):
        sid = f"sess-hide-{scope}"
        session_state.set_session_security(sid, SecurityContext(
            role="editor", username=_username(PERSON), agent=SOLO, is_admin_agent=False, session_scope=scope))
        try:
            with patch("api.hooks.pins.verify_session_match_async"), \
                    patch("api.hooks.routing.resolve_hook_chat_id", AsyncMock(return_value="chat-hide")):
                r = client.post("/v1/hooks/apps/open", json={"session_id": sid, "slug": "board"},
                                headers={"Authorization": "Bearer dummy"})
        finally:
            session_state._session_security.pop(sid, None)
        seen[scope] = (r.status_code, r.json().get("status"))
    assert seen == {"user": (200, "hidden"), "agent": (200, "hidden")}

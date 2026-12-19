"""A template's items on more than one agent: each agent its own triggers,
a trigger's task never meeting a scheduled task, a notification the template
ships paused, and a row from 2.0 found by its item."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from tests.mcp.test_community_agent_installer import (
    ADMIN_SUB,
    _install_admin,
    _write_template,
)

_TWICE_ITEMS = dict(
    tasks=[{"slug": "daily", "description": "Daily", "scope": "agent", "prompt": "the task",
            "schedule": {"type": "cron", "cron": "0 9 * * *"}, "default_state": "active"}],
    triggers=[{"slug": "daily", "description": "On mail", "scope": "agent", "prompt": "the trigger",
               "default_state": "active"},
              {"slug": "mine", "description": "Mine", "scope": "user", "prompt": "for me",
               "default_state": "active", "auto_create_for_new_users": True}],
    notifications=[{"slug": "quiet", "title": "Quiet", "body": "b", "scope": "agent",
                    "schedule": {"type": "cron", "cron": "0 7 * * *"}, "default_state": "paused"},
                   {"slug": "mine", "title": "Mine", "body": "b", "scope": "user",
                    "schedule": {"type": "cron", "cron": "0 8 * * *"}, "default_state": "paused",
                    "auto_create_for_new_users": True}],
)


def _install_quietly(tdir, slug):
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"mcps": []})), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()), \
            patch("services.notifications.notification_manager.fire_from_thread") as told:
        _install_admin(tdir, target_slug=slug)
    return told


def test_a_second_agent_from_one_template_gets_its_own_triggers(tmp_path, temp_db):
    from storage import database as db
    from storage.automation import trigger_store
    tdir = _write_template(tmp_path, slug="twice", **_TWICE_ITEMS)
    _install_quietly(tdir, "twice-a")
    told = _install_quietly(tdir, "twice-b")
    for agent in ("twice-a", "twice-b"):
        trig = trigger_store.find_template_trigger(agent, "daily")
        assert trig is not None and agent in trig["id"], agent
        # The trigger fires its own prompt, never the scheduled task of the same slug.
        assert db.get_dynamic_task(trig["task_id"])["prompt"] == "the trigger"
        assert db.find_template_task(agent, "daily")["prompt"] == "the task"
    # A person holds one trigger of a name: the second agent's is not added,
    # and they are told.
    assert trigger_store.find_template_trigger("twice-a", "mine", ADMIN_SUB) is not None
    assert trigger_store.find_template_trigger("twice-b", "mine", ADMIN_SUB) is None
    assert db.find_template_task("twice-b", "mine__task", ADMIN_SUB) is None
    (call,) = told.call_args_list
    assert call.kwargs["target"] == ADMIN_SUB and "already have a trigger" in call.kwargs["body"]


def test_a_notification_a_template_ships_paused_stays_paused(tmp_path, temp_db):
    from storage.automation import notification_store
    _install_quietly(_write_template(tmp_path, slug="twice", **_TWICE_ITEMS), "twice-a")
    assert notification_store.get_notification("notif-twice-quiet-twice-a")["enabled"] is False
    assert notification_store.get_notification(f"notif-twice-mine-twice-a-{ADMIN_SUB}")["enabled"] is False


def test_old_ids_found_by_item_slug(tmp_path, temp_db):
    """A trigger seeded under 2.0 keeps its id and is found by its item: a
    second seed adds nothing beside it."""
    from services.community import template_task_seeder as seeder
    from storage.automation import trigger_store
    from storage.pg import get_conn
    tdir = _write_template(tmp_path, slug="twice", **_TWICE_ITEMS)
    _install_quietly(tdir, "twice-a")
    trig = trigger_store.find_template_trigger("twice-a", "daily")
    with get_conn() as conn:
        conn.execute("UPDATE triggers SET id = 'trig-twice-daily-user-admin' WHERE id = %s", (trig["id"],))
        conn.commit()
    from services.community.community_agent_template_store import load_template_from_dir
    item = next(t for t in load_template_from_dir(tdir).triggers if t.slug == "daily")
    assert seeder._seed_trigger_with_paired_task(item, "twice-a", ADMIN_SUB, "twice") is False
    with get_conn() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM triggers WHERE agent = 'twice-a' "
                         "AND community_template_item_slug = 'daily'").fetchone()["n"]
    assert n == 1

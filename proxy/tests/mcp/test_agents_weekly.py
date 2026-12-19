"""The weekly update of a community agent: the one guard function, and the
take, which is the person's Update run by the platform."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from storage.agents import agent_store, db_personas
from storage.pg import get_conn
from tests.mcp import test_community_agent_updater as t

NOW = datetime(2026, 12, 6, 3, 30, tzinfo=timezone.utc)
V2 = dict(persona="# P v2", notes="notes v2", extra="extra v2", setup="setup v2", user_setup="user setup v2",
          daily_prompt="p2", weekly=True, monthly_body="b2", home_html="<p>v2</p>", lint_rubric="Is it tidy now?",
          style=True)
ENTRY = {"slug": "uptpl", "version": "3.0.0"}


@pytest.fixture
def two_parts(tmp_path, temp_db):
    """The updater tests' agent, its first update under 2.1 made: two parts
    at 2.0.0, ``agent.md`` empty."""
    from services.community import community_agent_updater as upd
    t._install_v1(tmp_path)
    t._apply(t._v2(tmp_path))
    assert db_personas.current(t.AGENT)["text"] == "# P v2"
    yield tmp_path
    upd._jobs.clear()
    upd._agent_locks.clear()


def _v3(tmp_path, sub="v3", **changes):
    from services.community.community_agent_template_store import load_template_from_dir
    return load_template_from_dir(t._template(tmp_path / sub, "3.0.0", **{**V2, "persona": "# P v3", **changes}))


def _record(template=None, *, seen_at=NOW - timedelta(days=2)) -> dict:
    from services.community import agents_weekly
    record = agent_store.get_community_template_data(t.AGENT) or {}
    if template is not None:
        record["seen"] = agents_weekly.seen_mark(template, seen_at, t.AGENT)
    return record


def _may(template, record=None, entry=None):
    from services.community import agents_weekly
    with patch("services.mcp.mcp_registry.get_all_manifests", return_value={}):
        return agents_weekly.may_take(t.AGENT, record if record is not None else _record(template), template,
                                      entry or ENTRY, NOW)


def test_the_weekly_job_takes_a_version_that_changes_the_community_part_alone(two_parts):
    assert _may(_v3(two_parts)) is None


def test_a_whole_persona_never_moves_by_itself(tmp_path, temp_db):
    from services.community import agents_weekly
    t._install_v1(tmp_path)
    assert _may(_v3(tmp_path)) == agents_weekly.ONE_PART


def test_the_weekly_job_takes_only_the_text_it_saw_a_day_before(two_parts):
    from services.community import agents_weekly
    v3 = _v3(two_parts)
    assert _may(v3, _record()) == agents_weekly.NOT_SEEN
    assert _may(v3, _record(v3, seen_at=NOW - timedelta(hours=20))) == agents_weekly.NOT_SEEN
    assert _may(v3, _record(v3, seen_at=NOW - timedelta(days=1))) is None


def test_a_changed_text_under_the_same_version_starts_the_day_again(two_parts):
    from services.community import agents_weekly
    seen = _record(_v3(two_parts))
    other = _v3(two_parts, sub="v3b", persona="# P v3, said again")
    assert _may(other, seen) == agents_weekly.NOT_SEEN


def test_a_manager_can_keep_one_agent_as_it_is(two_parts):
    from services.community import agents_weekly
    assert agent_store.set_weekly_persona_update(t.AGENT, False)
    assert _may(_v3(two_parts)) == agents_weekly.KEPT_AS_IT_IS


def test_the_weekly_take_never_writes_agent_md(two_parts):
    """What ``agent.md`` holds decides nothing and is never written: its own
    lines, or a copy of the community's text at its head, which the prompt
    reads once."""
    v3 = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    path = t._agent_dir() / "config" / "agent.md"
    path.write_text("# P v2\n\nSign as the desk.\n", encoding="utf-8")
    assert _may(v3) is None
    took, _fired = _take(two_parts, v3)
    assert took is True and path.read_text(encoding="utf-8") == "# P v2\n\nSign as the desk.\n"
    assert db_personas.current(t.AGENT)["text"] == "# P v3"


@pytest.mark.parametrize("change", [
    {"daily_prompt": "p3"},                              # a task
    {"weekly": False},                                   # a task dropped
    {"notes": "notes v3"},                               # a context file
    {"lint_rubric": "Is it tidier?"},                    # a check
    {"style": False},                                    # a check dropped
    {"home_html": "<p>v3</p>"},                          # an app's page
    {"monthly_body": "b3"},                              # a notification
    {"setup": "setup v3"},                               # the setup guide
])
def test_the_weekly_job_takes_a_version_that_changes_more_than_the_text(two_parts, change):
    assert _may(_v3(two_parts, **change)) is None


def test_the_version_never_waits_for_a_tool(two_parts):
    """A core tool the platform gained, a required MCP or a skill package the
    agent does not have: none holds the version back."""
    from services.community.community_agent_template_store import (
        McpRequirement,
        SkillPackageRequirement,
    )
    from services.mcp import mcp_registry
    known = list(mcp_registry.core_mcp_names())
    v3 = _v3(two_parts)
    v3.mcps = [McpRequirement(name="weather-mcp")]
    v3.skill_packages = [SkillPackageRequirement(name="hiring")]
    with patch("services.mcp.mcp_registry.core_mcp_names", return_value=[*known, "brand-new-core"]):
        assert _may(v3, _record(v3)) is None


def _manifest(name: str, label: str, mode: str = "auto"):
    from types import SimpleNamespace
    return SimpleNamespace(name=name, label=label, assignment_mode=mode, category="tools", skills=[])


def _requiring(template, *names: str):
    """``template`` again, its folder's ``mcps.json`` requiring ``names`` (the
    catalog serves the folder, so the change is written there)."""
    import json

    from services.community.community_agent_template_store import load_template_from_dir
    (template.source_dir / "mcps.json").write_text(json.dumps({"required": [{"name": n} for n in names]}))
    return load_template_from_dir(template.source_dir)


def _take_with_tools(tmp_path, template, *, visible=(), installed=(), catalog=(), entry=ENTRY):
    """The weekly take with the tools this install has: ``installed``
    manifests, of which ``visible`` a manager may turn on, and ``catalog``
    the community catalog's entries."""
    manifests = {m.name: m for m in installed}
    with patch("services.mcp.mcp_registry.get_visible_mcps_for_agent", return_value=list(visible)), \
            patch("services.mcp.mcp_registry.get_manifest", side_effect=manifests.get):
        return _take(tmp_path, template, entry=entry, catalog_mcps=catalog)


def test_a_tool_a_manager_may_turn_on_is_on_after_the_update(two_parts):
    from services.community import agents_weekly
    from storage.mcp import mcp_store
    weather = _manifest("weather-mcp", "Weather")
    v3 = _requiring(_v3(two_parts), "weather-mcp")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take_with_tools(two_parts, v3, visible=[weather], installed=[weather])
    assert took is True
    assert "weather-mcp" in mcp_store.get_manager_enabled_mcps(t.AGENT)
    assert agents_weekly.TOOL_ON.format(name="Weather") in _body(fired)
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"


def _requests(name: str) -> list[dict]:
    from storage.mcp import mcp_request_store
    return [r for r in mcp_request_store.list_requests_for_agent(t.AGENT) if r["mcp_name"] == name]


def test_a_tool_a_manager_may_not_turn_on_is_asked_of_the_admins_once(two_parts):
    """An installed tool no instance gives this agent: the version moves,
    the admins get one request, and a later version never asks again, even
    after an admin's no."""
    from services.community import agents_weekly
    from storage.mcp import mcp_request_store, mcp_store
    vault = _manifest("vault-mcp", "Vault", mode="explicit")
    v3 = _requiring(_v3(two_parts), "vault-mcp")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take_with_tools(two_parts, v3, installed=[vault])
    assert took is True
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"
    assert "vault-mcp" not in mcp_store.get_manager_enabled_mcps(t.AGENT)
    assert agents_weekly.TOOL_ASKED.format(name="Vault") in _body(fired)
    [row] = _requests("vault-mcp")
    assert row["requested_by"] == "" and row["status"] == mcp_request_store.PENDING
    admins = [c for c in fired.call_args_list if c.kwargs.get("title") == "MCP request pending"]
    assert admins and admins[0].kwargs["body"].startswith("The weekly update requested Vault for ")
    from services.notifications import notification_manager
    assert row["reason"] == f"Version 3.0.0 of {notification_manager.agent_label(t.AGENT)} needs it."
    assert admins[0].kwargs["body"].endswith(f"\n\nReason: {row['reason']}")
    mcp_request_store.update_status(row["id"], mcp_request_store.REJECTED)
    v4 = _requiring(_v3_lint(two_parts, sub="v4", version="4.0.0"), "vault-mcp")
    agent_store.set_community_template_data(t.AGENT, _record(v4))
    took, fired = _take_with_tools(two_parts, v4, installed=[vault], entry={**ENTRY, "version": "4.0.0"})
    assert took is True
    assert len(_requests("vault-mcp")) == 1
    assert not [line for line in _body(fired) if line.startswith("A new tool") or line.startswith("Left out")]


def test_a_tool_asked_before_is_never_asked_again(two_parts):
    """A request for the tool and agent that an admin already answered: no
    second request and no line."""
    from storage.mcp import mcp_request_store
    vault = _manifest("vault-mcp", "Vault", mode="explicit")
    row = mcp_request_store.create_request("vault-mcp", t.AGENT, t.ADMIN_SUB, "asked by hand")
    mcp_request_store.update_status(row["id"], mcp_request_store.REJECTED)
    v3 = _requiring(_v3(two_parts), "vault-mcp")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take_with_tools(two_parts, v3, installed=[vault])
    assert took is True
    assert len(_requests("vault-mcp")) == 1
    assert not [line for line in _body(fired) if line.startswith("A new tool")]


def test_a_tool_not_installed_is_asked_of_the_admins_by_its_label(two_parts):
    from services.community import agents_weekly
    v3 = _requiring(_v3(two_parts), "maps-mcp")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take_with_tools(two_parts, v3, catalog=[{"name": "maps-mcp", "label": "Maps"}])
    assert took is True
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"
    assert agents_weekly.TOOL_ASKED.format(name="Maps") in _body(fired)
    assert len(_requests("maps-mcp")) == 1


def test_the_weekly_job_waits_for_a_platform_its_floor_allows(two_parts):
    from services.community import agents_weekly
    assert _may(_v3(two_parts), entry={**ENTRY, "platform_min_version": "99.0.0"}) == agents_weekly.FLOOR


def _take(tmp_path, template, *, now=NOW, entry=ENTRY, catalog_mcps=()):
    from services.community import agents_weekly
    fired = AsyncMock()
    with t._catalog_serves(tmp_path, template), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
            patch("services.community.community_agents_catalog.fetch_registry",
                  new=AsyncMock(return_value={"mcps": [], "agents": []})), \
            patch("services.community.community_catalog.fetch_registry",
                  new=AsyncMock(return_value={"mcps": list(catalog_mcps)})), \
            patch("services.notifications.notification_manager.fire_notification", new=fired):
        took = asyncio.run(agents_weekly.take(t.AGENT, entry, now))
    return took, fired


def _members_state() -> dict:
    with get_conn() as conn:
        tasks = conn.execute("SELECT name, prompt FROM dynamic_tasks WHERE agent=%s ORDER BY name",
                             (t.AGENT,)).fetchall()
    return {"tasks": [(r["name"], r["prompt"]) for r in tasks],
            "files": sorted(p.name for p in (t._agent_dir() / "config").rglob("*"))}


def test_the_weekly_take_writes_the_new_text_and_the_version_alone(two_parts):
    v3 = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    before = _members_state()
    took, fired = _take(two_parts, v3)
    assert took is True
    assert db_personas.current(t.AGENT)["text"] == "# P v3"
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"
    assert (t._agent_dir() / "config" / "agent.md").read_text(encoding="utf-8") == ""
    # No member's copy, item or file moved: the take is not an update.
    assert _members_state() == before
    # The text it replaced can be read: an earlier community row.
    assert "2.0.0" in [r["version"] for r in db_personas.kept(t.AGENT)]
    titles = [c.kwargs["title"] for c in fired.call_args_list]
    assert titles and all(title.endswith("was updated to version 3.0.0") for title in titles)
    assert all(c.kwargs["body"] == "Only the community's text changed." for c in fired.call_args_list)


def test_the_weekly_take_tells_the_managers_one_sentence(two_parts):
    (t._agent_dir() / "config" / "agent.md").write_text("Sign as the desk.\n", encoding="utf-8")
    v3 = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    _took, fired = _take(two_parts, v3)
    assert {c.kwargs["body"] for c in fired.call_args_list} == {"Only the community's text changed."}


def test_an_agent_with_no_manager_tells_its_admins(two_parts):
    v3 = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    with patch("storage.identity.db_users.get_agent_users", return_value=[]):
        _took, fired = _take(two_parts, v3)
    assert [c.kwargs["scope"] for c in fired.call_args_list] == ["admin"]


def test_a_version_the_guard_refuses_is_left_and_nothing_moves(two_parts):
    v3 = _v3(two_parts, daily_prompt="p3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    before = _members_state()
    took, fired = _take(two_parts, v3, entry={**ENTRY, "platform_min_version": "99.0.0"})
    assert took is False and fired.call_count == 0
    assert _members_state() == before
    assert db_personas.current(t.AGENT)["text"] == "# P v2"
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "2.0.0"


def test_the_agents_switch_off_takes_nothing(two_parts):
    from services.community import agents_weekly
    v3 = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    registry = AsyncMock(return_value={"agents": [ENTRY]})
    with patch("services.community.agents_weekly.enabled", return_value=False), \
            patch("services.community.community_agents_catalog.fetch_registry", new=registry):
        assert asyncio.run(agents_weekly.run_pass(NOW)) == {"taken": [], "left": []}
    assert db_personas.current(t.AGENT)["text"] == "# P v2"


def test_the_daily_notice_records_the_text_it_saw(two_parts, monkeypatch):
    from services.community import agents_weekly, community_agent_updater as upd
    v3 = _v3(two_parts)
    monkeypatch.setattr(upd, "_last_notify_sweep", float("-inf"))
    registry = AsyncMock(return_value={"agents": [ENTRY]})
    with t._catalog_serves(two_parts, v3), \
            patch("services.community.community_agents_catalog.fetch_registry", new=registry), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio.run(upd.maybe_notify_updates())
    seen = (agent_store.get_community_template_data(t.AGENT) or {}).get("seen") or {}
    assert seen["version"] == "3.0.0" and seen["whole"] == agents_weekly.version_sig(v3, t.AGENT)


def test_the_daily_notice_of_an_agent_with_no_manager_tells_its_admins(two_parts, monkeypatch):
    from services.community import community_agent_updater as upd
    v3 = _v3(two_parts)
    monkeypatch.setattr(upd, "_last_notify_sweep", float("-inf"))
    registry = AsyncMock(return_value={"agents": [ENTRY]})
    fired = AsyncMock()
    with t._catalog_serves(two_parts, v3), \
            patch("services.community.community_agents_catalog.fetch_registry", new=registry), \
            patch("storage.identity.db_users.get_agent_users", return_value=[]), \
            patch("services.notifications.notification_manager.fire_notification", new=fired):
        asyncio.run(upd.maybe_notify_updates())
    assert [c.kwargs["scope"] for c in fired.call_args_list] == ["admin"]
    assert fired.call_args.kwargs["title"].endswith("is ready")


def test_the_agents_pass_runs_while_the_apps_switch_is_off(monkeypatch):
    """The weekly run starts for the Agents switch alone, and a failure of
    the apps' pass never skips the agents' pass."""
    import storage.database as db
    from services.community import agents_weekly, catalog_auto_update as cau
    values = {cau.SWITCH: "0", cau.LAST_RUN_KEY: (NOW - timedelta(days=9)).isoformat()}
    monkeypatch.setattr(db, "get_platform_setting", lambda k: values.get(k, ""))
    monkeypatch.setattr(db, "set_platform_setting", values.__setitem__)
    monkeypatch.setattr(cau.weekly_window, "now_utc", lambda: NOW)
    spawned: list = []
    monkeypatch.setattr(cau, "spawn", lambda coro, **_kw: spawned.append(coro))
    passes: list[str] = []

    async def agents(_now):
        passes.append("agents")

    async def apps(_now):
        raise RuntimeError("the catalog answered nonsense")
    monkeypatch.setattr(agents_weekly, "run_pass", agents)
    monkeypatch.setattr(cau, "run", apps)
    asyncio.run(cau.maybe_run_weekly())
    assert len(spawned) == 1
    asyncio.run(spawned[0])
    values[cau.SWITCH] = "1"
    asyncio.run(cau.weekly(NOW))
    assert passes == ["agents", "agents"]


def test_the_daily_mark_lands_only_on_the_record_it_read(two_parts):
    """One statement, on the record that still names the version read; and
    nothing while an update holds the agent."""
    from services.community import community_agent_updater as upd
    mark = {"version": "3.0.0", "sha256": "abc", "at": NOW.isoformat()}
    before = agent_store.get_community_template_data(t.AGENT)
    assert not agent_store.mark_community_template(t.AGENT, "1.0.0", "seen", mark)
    assert agent_store.get_community_template_data(t.AGENT) == before
    assert agent_store.mark_community_template(t.AGENT, "2.0.0", "seen", mark)
    assert agent_store.get_community_template_data(t.AGENT) == {**before, "seen": mark}
    template = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, before)

    async def go(held: bool) -> None:
        data = agent_store.get_community_template_data(t.AGENT)
        fetched = {("uptpl", "3.0.0"): template}
        if held:
            async with upd.agent_lock(t.AGENT):
                await upd._record_seen(t.AGENT, data, "uptpl", "3.0.0", fetched)
        else:
            await upd._record_seen(t.AGENT, data, "uptpl", "3.0.0", fetched)
    asyncio.run(go(True))
    assert "seen" not in agent_store.get_community_template_data(t.AGENT)
    asyncio.run(go(False))
    assert agent_store.get_community_template_data(t.AGENT)["seen"]["version"] == "3.0.0"


def test_the_weekly_pass_fetches_a_template_once(monkeypatch, tmp_path):
    """Eleven agents of one set mean one download: the run keeps each
    template it fetched, and removes its folder at the run's end."""
    from types import SimpleNamespace

    from services.community import agents_weekly, community_agents_catalog
    calls: list[str] = []
    folder = tmp_path / "fetched"
    folder.mkdir()

    async def fetch(slug):
        calls.append(slug)
        return SimpleNamespace(version="3.0.0"), folder
    monkeypatch.setattr(community_agents_catalog, "fetch_template", fetch)
    fetched: dict = {}

    async def go():
        first = await agents_weekly._template_of(ENTRY, fetched)
        second = await agents_weekly._template_of(ENTRY, fetched)
        await agents_weekly._drop(fetched)
        return first, second
    first, second = asyncio.run(go())
    assert first is second and calls == ["uptpl"] and not folder.exists()


# ── the whole version: the person's Update, run by the platform ─────────────

REPORT = {"slug": "report", "description": "Weekly report", "scope": "agent", "prompt": "r",
          "schedule": {"type": "cron", "cron": "0 9 * * 5"}, "default_state": "paused"}
DIGEST = {"slug": "digest", "description": "Morning digest", "scope": "agent", "prompt": "d",
          "schedule": {"type": "cron", "cron": "0 7 * * *"}, "default_state": "active"}
LEAD = {"slug": "lead", "description": "New lead", "scope": "agent", "prompt": "l", "default_state": "paused"}
REMIND = {"slug": "remind", "title": "Pay the bills", "body": "b", "scope": "agent",
          "schedule": {"type": "cron", "cron": "0 9 * * 2"}, "default_state": "paused"}


def _v3_with_items(tmp_path, **changes):
    return _v3(tmp_path, more_tasks=[REPORT, DIGEST], triggers=[LEAD], more_notifications=[REMIND], **changes)


def _row(table: str, item: str) -> dict:
    with get_conn() as conn:
        row = conn.execute(f"SELECT * FROM {table} WHERE agent=%s AND community_template_item_slug=%s",
                           (t.AGENT, item)).fetchone()
    assert row is not None, item
    return dict(row)


def test_the_weekly_take_is_the_persons_update_run_by_the_platform(two_parts):
    """One road: the take calls the update's own tail, as nobody, with no
    consent; it never writes a second copy of its steps."""
    from services.community import community_agent_updater as upd
    v3 = _v3(two_parts, daily_prompt="p3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    calls: list = []
    real = upd._apply_now

    async def spy(*args, **kwargs):
        calls.append((args[0], args[2], args[3], kwargs))
        return await real(*args, **kwargs)
    with patch.object(upd, "_apply_now", new=spy):
        took, _fired = _take(two_parts, v3)
    assert took is True
    assert calls == [(t.AGENT, "", "", {"app_consent": None, "check_consent": None, "weekly": True})]


def test_the_weekly_take_brings_every_piece_nobody_changed(two_parts):
    v3 = _v3_with_items(two_parts, daily_prompt="p3", notes="notes v3", setup="setup v3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, _fired = _take(two_parts, v3)
    assert took is True
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"
    assert db_personas.current(t.AGENT)["text"] == "# P v3"
    config_dir = t._agent_dir() / "config"
    assert (config_dir / "context" / "notes.md").read_text(encoding="utf-8") == "notes v3"
    assert (config_dir / "context" / "setup.md").read_text(encoding="utf-8") == "setup v3"
    assert {r[1] for r in _members_state()["tasks"] if r[0] == "Daily"} == {"p3"}
    # agent.md is the managers' part, and the weekly update never writes it.
    assert (config_dir / "agent.md").read_text(encoding="utf-8") == ""


def test_a_new_item_arrives_as_the_template_marks_it(two_parts):
    """The install's rule, one rule: a task, a trigger or a scheduled
    notification the template marks paused arrives paused, one marked
    active runs."""
    from storage.automation import notification_store
    v3 = _v3_with_items(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, _fired = _take(two_parts, v3)
    assert took is True
    assert _row("dynamic_tasks", "report")["enabled"] is False
    assert _row("dynamic_tasks", "digest")["enabled"] is True
    assert _row("triggers", "lead")["enabled"] is False
    remind = notification_store.get_notification(f"notif-uptpl-remind-{t.AGENT}")
    assert remind is not None and not remind["enabled"]


def test_a_piece_someone_changed_is_never_overwritten(two_parts):
    """A file and a member's task a person changed stay; the file's new
    version lands beside it, and the managers' notice names both."""
    from services.community import agents_weekly
    config_dir = t._agent_dir() / "config"
    (config_dir / "context" / "notes.md").write_text("my own notes", encoding="utf-8")
    from storage.pg import get_conn as conn_of
    with conn_of() as conn:
        conn.execute("UPDATE dynamic_tasks SET prompt='mine' WHERE agent=%s AND community_template_item_slug='daily' "
                     "AND created_by=%s", (t.AGENT, t.MEMBER_SUB))
        conn.commit()
    v3 = _v3(two_parts, notes="notes v3", daily_prompt="p3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    assert (config_dir / "context" / "notes.md").read_text(encoding="utf-8") == "my own notes"
    assert (config_dir / "community" / "3.0.0" / "context" / "notes.md").read_text(encoding="utf-8") == "notes v3"
    with conn_of() as conn:
        mine = conn.execute("SELECT prompt FROM dynamic_tasks WHERE agent=%s AND community_template_item_slug='daily' "
                            "AND created_by=%s", (t.AGENT, t.MEMBER_SUB)).fetchone()
    assert mine["prompt"] == "mine"
    body = fired.call_args.kwargs["body"]
    assert agents_weekly.LEFT.format(items="context/notes.md, the task 'daily'") in body.split("\n")


def test_the_managers_hear_once_what_arrived_and_no_member_does(two_parts):
    v3 = _v3_with_items(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    assert [(c.kwargs["scope"], c.kwargs.get("target")) for c in fired.call_args_list] == [("user", t.ADMIN_SUB)]
    assert fired.call_args.kwargs["title"].endswith("was updated to version 3.0.0")
    assert fired.call_args.kwargs["body"].split("\n") == [
        "A new task is paused: Weekly report.",
        "A new task is on: Morning digest.",
        "A new trigger is paused: New lead.",
        "A new scheduled notification is paused: Pay the bills.",
        "Updated: the community's text of the persona.",
    ]


def test_the_weekly_take_records_no_consent(two_parts):
    """The record's consents to the checks and each app's consent stay the
    ones a person gave: the take writes none for the new version, though
    the version changes a check and an app."""
    from storage.apps import db_catalog_apps
    v3 = _v3(two_parts, lint_rubric="Is it tidier?", home_html="<p>v3</p>")
    record = _record(v3)
    agent_store.set_community_template_data(t.AGENT, record)
    held_checks = dict(record["consent"]["checks"])
    held_apps = {r["slug"]: r["consent"] for r in db_catalog_apps.list_for_template(t.AGENT, "uptpl")}
    took, _fired = _take(two_parts, v3)
    assert took is True
    after = agent_store.get_community_template_data(t.AGENT) or {}
    assert after["version"] == "3.0.0" and after["consent"]["checks"] == held_checks
    assert {r["slug"]: r["consent"] for r in db_catalog_apps.list_for_template(t.AGENT, "uptpl")} == held_apps
    assert held_checks["lint"]["sig"] != next(c.sig for c in v3.checks if c.name == "lint")


def test_a_skill_with_code_waits_for_an_admin_while_the_version_moves(two_parts):
    """The manager's road for a skill package: a version that changes more
    than its skills' text waits for an admin, told once; the agent's version
    moves all the same."""
    import json
    from types import SimpleNamespace

    from services.community import skills_installer
    from services.community.community_agent_template_store import load_template_from_dir
    folder = _v3(two_parts).source_dir
    (folder / "skills.json").write_text(json.dumps({"required": [{"name": "hiring", "version": "1.2.0"}]}))
    v3 = load_template_from_dir(folder)
    record = _record(v3)
    record["skill_packages"] = [{"name": "hiring", "skills": [], "version": "1.1.0"}]
    agent_store.set_community_template_data(t.AGENT, record)
    low = SimpleNamespace(name="hiring", version="1.1.0", label="Hiring", category="skill")
    waits = skills_installer.WaitsForAdmin("hiring", "1.2.0", "it changes more than its skills' text")
    install = AsyncMock(side_effect=waits)
    told = AsyncMock()
    with patch("services.mcp.mcp_registry.get_manifest", return_value=low), \
            patch("storage.mcp.mcp_store.get_manager_enabled_mcps", return_value=["hiring"]), \
            patch("storage.mcp.mcp_store.get_mcp_agents", return_value=[t.AGENT]), \
            patch("services.mcp.mcp_updater.skills_auto_update_enabled", return_value=True), \
            patch.object(skills_installer, "install_skill_package_from_catalog", new=install), \
            patch.object(skills_installer, "tell_admins_waiting_once", new=told):
        took, fired = _take(two_parts, v3)
    assert took is True
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"
    assert install.await_args.kwargs == {"unattended": True}
    assert told.await_count == 1
    assert "The skill Hiring waits for an admin: it changes more than its skills' text." in \
        fired.call_args.kwargs["body"].split("\n")


def test_an_update_that_stops_halfway_stays_on_its_version_and_says_what_moved(two_parts):
    """The version, the record and the community's text move last, in one
    write: an update that stops before it stays on its old version, the
    managers are told what had already changed, the history keeps the line,
    and the next weekly look resumes and takes it."""
    from services.community import agents_weekly
    from storage.mcp import mcp_autoupdate_store as log_store
    v3 = _v3(two_parts, notes="notes v3", lint_rubric="Is it tidier?")
    agent_store.set_community_template_data(t.AGENT, _record(v3))

    def broken(*_args, **_kwargs):
        raise RuntimeError("the disk is full")
    with patch("services.community.community_checks.layer", new=broken):
        took, fired = _take(two_parts, v3)
    assert took is False
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "2.0.0"
    assert db_personas.current(t.AGENT)["text"] == "# P v2"
    assert (t._agent_dir() / "config" / "context" / "notes.md").read_text(encoding="utf-8") == "notes v3"
    assert fired.call_args.kwargs["title"].endswith("to version 3.0.0 stopped")
    assert fired.call_args.kwargs["body"].split("\n") == [
        agents_weekly.STOPPED_BODY.format(old="2.0.0"), agents_weekly.STOPPED_MOVED, "Updated: context/notes.md."]
    line = log_store.recent_runs(5, kinds=None)[0]
    assert (line["kind"], line["status"], line["error"]) == ("agent", "failed", "the disk is full")
    took, _fired = _take(two_parts, v3)
    assert took is True
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"
    assert db_personas.current(t.AGENT)["text"] == "# P v3"


def test_a_persons_update_that_stops_reads_as_before(two_parts):
    """The failure that carries its report reads as its cause, so a
    person's Update says what it said."""
    v3 = _v3(two_parts, notes="notes v3")

    def broken(*_args, **_kwargs):
        raise RuntimeError("the disk is full")
    with patch("services.community.community_checks.layer", new=broken), pytest.raises(RuntimeError) as caught:
        t._apply(v3)
    assert str(caught.value) == "the disk is full"
    assert "context/notes.md" in caught.value.report["replaced"]


def test_each_weekly_look_writes_one_line_of_the_history(two_parts):
    """A version taken, and one that waits with its reason in a person's
    words; nothing newer writes nothing."""
    from services.community import agents_weekly
    from storage.mcp import mcp_autoupdate_store as log_store
    v3 = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, _fired = _take(two_parts, v3, entry={**ENTRY, "platform_min_version": "99.0.0"})
    assert took is False
    took, _fired = _take(two_parts, v3)
    assert took is True
    assert _take(two_parts, v3)[0] is None
    lines = log_store.recent_runs(10, kinds=None)
    assert [(r["kind"], r["mcp_name"], r["old_version"], r["new_version"], r["status"], r["error"])
            for r in lines] == [
        ("agent", t.AGENT, "2.0.0", "3.0.0", "updated", ""),
        ("agent", t.AGENT, "2.0.0", "3.0.0", "waits", agents_weekly.FLOOR),
    ]
    assert lines[0]["label"] and log_store.recent_runs(10) == []


def test_a_whole_persona_waits_and_the_history_says_why(tmp_path, temp_db):
    from services.community import agents_weekly
    from storage.mcp import mcp_autoupdate_store as log_store
    t._install_v1(tmp_path)
    v3 = _v3(tmp_path)
    seen = agents_weekly.seen_mark(v3, NOW - timedelta(days=2), t.AGENT)
    agent_store.set_community_template_data(t.AGENT, {**(agent_store.get_community_template_data(t.AGENT) or {}),
                                                      "seen": seen})
    took, fired = _take(tmp_path, v3)
    assert took is False and fired.call_count == 0
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "1.0.0"
    assert [(r["status"], r["error"]) for r in log_store.recent_runs(5, kinds=None)] == \
        [("waits", agents_weekly.ONE_PART)]


# ── the weekly road's own rules: an app's release, a mandatory check ────────

SERVER_V3 = t.SERVER.replace('"ok"', '"ok, version 3"')


def _app_row(sub: str) -> dict:
    from storage import database as db
    row = db.get_app_by_slug(t.AGENT, db.get_username_by_sub(sub), "home")
    assert row is not None
    return row


@pytest.fixture
def two_parts_with_a_program(tmp_path, temp_db):
    """The agent with its app running a program of its own, every yes given:
    installed with the server, then updated to 2.0.0 by an admin."""
    from services.community import community_agent_updater as upd
    t._install_v1(tmp_path, servers=["home"], home_server=t.SERVER)
    t._apply(t._v2(tmp_path, home_server=t.SERVER), servers=["home"])
    yield tmp_path
    upd._jobs.clear()
    upd._agent_locks.clear()


def test_the_weekly_update_leaves_an_apps_changed_program_on_its_card(two_parts_with_a_program):
    """A release that changes the app's program, nothing else: on every copy
    the live release stays and the new one waits for a yes, the agent's
    version moves, and the notice names the app as waiting, never as updated."""
    from storage.apps import db_catalog_apps
    live = {sub: _app_row(sub)["release_path"] for sub in (t.ADMIN_SUB, t.MEMBER_SUB)}
    v3 = _v3(two_parts_with_a_program, home_server=SERVER_V3)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts_with_a_program, v3)
    assert took is True
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "3.0.0"
    for sub in (t.ADMIN_SUB, t.MEMBER_SUB):
        row = _app_row(sub)
        assert row["release_path"] == live[sub] and int(row["pending_release"] or 0) > 0
    assert db_catalog_apps.get(t.AGENT, "home")["version"] == "3.0.0"
    body = fired.call_args.kwargs["body"].split("\n")
    assert "Waiting for approval on their cards: home (admin), home (viewer)." in body
    assert not any(line.startswith("Updated:") and "the app 'home'" in line for line in body)


def test_an_app_that_gains_a_server_waits_on_every_copy_in_a_weekly_update(two_parts):
    from services.apps import app_deploy
    v3 = _v3(two_parts, home_server=t.SERVER)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    for sub in (t.ADMIN_SUB, t.MEMBER_SUB):
        row = _app_row(sub)
        assert int(row["pending_release"] or 0) > 0 and app_deploy.status(row)["adds_server"] is True
    assert "Waiting for approval on their cards: home (admin), home (viewer)." in \
        fired.call_args.kwargs["body"].split("\n")


def test_a_release_that_changes_the_page_alone_goes_live_in_a_weekly_update(two_parts):
    live = {sub: _app_row(sub)["release_path"] for sub in (t.ADMIN_SUB, t.MEMBER_SUB)}
    v3 = _v3(two_parts, home_html="<p>v3</p>")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    for sub in (t.ADMIN_SUB, t.MEMBER_SUB):
        row = _app_row(sub)
        assert row["release_path"] != live[sub] and not int(row["pending_release"] or 0)
    updated = next(line for line in fired.call_args.kwargs["body"].split("\n") if line.startswith("Updated:"))
    assert "the app 'home' of admin" in updated and "the app 'home' of viewer" in updated


def test_a_new_apps_first_release_waits_on_its_card_in_a_weekly_update(two_parts):
    """An app the version adds is no page-only change: each member's copy
    arrives waiting for a yes."""
    import json
    import shutil

    from services.community.community_agent_template_store import load_template_from_dir
    from storage import database as db
    folder = _v3(two_parts).source_dir
    # A page and nothing else, which no one would need to approve at an install.
    shutil.copytree(folder / "user-apps" / "home", folder / "user-apps" / "notes")
    (folder / "user-apps" / "notes" / "app.json").write_text(json.dumps({"title": "Notes"}))
    v3 = load_template_from_dir(folder)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    for sub in (t.ADMIN_SUB, t.MEMBER_SUB):
        row = db.get_app_by_slug(t.AGENT, db.get_username_by_sub(sub), "notes")
        assert row is not None and int(row["pending_release"] or 0) > 0
    assert "Waiting for approval on their cards: notes (admin), notes (viewer)." in \
        fired.call_args.kwargs["body"].split("\n")


def _lint():
    from services.checks import documents
    found = documents.load_check(t.AGENT, "", "lint")
    assert found is not None
    return found


SCRIPT = {"script": {"run": "check.py", "timeout": 30}, "_script": "print('ok')\n"}
REACHES_MORE = {
    "script": SCRIPT,
    "judge_tools": {"judge": {"rubric": "Is it tidy now?", "mcps": ["display-mcp"]}},
    "handler": {"handler": {"app": "home", "handler": "judge"}},
}


def _v3_lint(tmp_path, sub="v3", version="3.0.0", **lint):
    """A version whose check ``lint`` carries ``lint`` (a script, its judge's
    tools, a handler) beside the rest of version 3."""
    from services.community.community_agent_template_store import load_template_from_dir
    persona = "# P v3" if version == "3.0.0" else "# P v4"
    return load_template_from_dir(t._template(tmp_path / sub, version, **{**V2, "persona": persona, "lint_extra": lint}))


def _body(fired) -> list[str]:
    return fired.call_args.kwargs["body"].split("\n")


def _waiting() -> dict[str, str]:
    """The checks whose new version waits for a manager, by their stored copy."""
    from services.community import community_checks
    return {name: w["new_path"] for name, w in community_checks.waiting_check_versions(t.AGENT).items()}


def test_an_unchanged_mandatory_check_takes_its_new_text_and_stays_mandatory(two_parts):
    assert _lint().mandatory is True
    v3 = _v3(two_parts, lint_rubric="Is it tidier?")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    lint = _lint()
    assert lint.mandatory is True and lint.doc["judge"]["rubric"] == "Is it tidier?"
    updated = next(line for line in _body(fired) if line.startswith("Updated:"))
    assert "the check 'lint'" in updated
    assert _waiting() == {}


def test_a_check_a_manager_made_mandatory_takes_its_new_text_and_stays_so(two_parts):
    """However a check became mandatory, one answer: ``style`` came offered
    and a manager made it mandatory on the Checks page."""
    import json

    from services.checks import documents
    from services.community.community_agent_template_store import load_template_from_dir
    style = documents.load_check(t.AGENT, "", "style")
    assert style is not None and not style.mandatory
    documents.write_check(t.AGENT, "", dict(style.doc, mandatory=True), None, updated_by="manager")
    folder = _v3(two_parts).source_dir
    doc = json.loads((folder / "checks" / "style" / "check.json").read_text())
    doc["judge"]["rubric"] = "House style, version 3?"
    (folder / "checks" / "style" / "check.json").write_text(json.dumps(doc))
    v3 = load_template_from_dir(folder)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    style = documents.load_check(t.AGENT, "", "style")
    assert style is not None and style.mandatory is True and style.doc["judge"]["rubric"] == "House style, version 3?"


def test_an_unchanged_offered_check_takes_its_new_text_and_stays_offered(two_parts):
    import json

    from services.checks import documents
    from services.community import agents_weekly
    from services.community.community_agent_template_store import load_template_from_dir
    folder = _v3(two_parts).source_dir
    doc = json.loads((folder / "checks" / "style" / "check.json").read_text())
    doc["judge"]["rubric"] = "House style, version 3?"
    (folder / "checks" / "style" / "check.json").write_text(json.dumps(doc))
    v3 = load_template_from_dir(folder)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    style = documents.load_check(t.AGENT, "", "style")
    assert style is not None and not style.mandatory and style.doc["judge"]["rubric"] == "House style, version 3?"
    assert agents_weekly.CHECKS_OFFERED.format(items="style") not in _body(fired)


def test_a_check_someone_edited_keeps_its_text(two_parts):
    from services.checks import documents
    from services.community import agents_weekly
    lint = _lint()
    documents.write_check(t.AGENT, "", dict(lint.doc, judge=dict(lint.doc["judge"], rubric="Our own words?")),
                          None, updated_by="manager")
    v3 = _v3(two_parts, lint_rubric="Is it tidier?")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    assert _lint().doc["judge"]["rubric"] == "Our own words?"
    assert agents_weekly.LEFT.format(items="the check 'lint'") in _body(fired)


@pytest.mark.parametrize("change", list(REACHES_MORE))
def test_a_check_whose_new_version_runs_or_reaches_more_waits_for_a_manager(two_parts, change):
    """A gained script, a tool its judge gains, a handler: the check keeps
    judging with what it has and stays mandatory, the notice names it, and
    a manager's take puts the new version in force, mandatory."""
    from services.community import (
        agents_weekly,
        community_agent_updater as upd,
    )
    v3 = _v3_lint(two_parts, **REACHES_MORE[change])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    lint = _lint()
    assert lint.mandatory is True and lint.doc["judge"]["rubric"] == "Is it tidy now?"
    assert not lint.script_sha256 and not lint.doc.get("handler") and not lint.doc["judge"].get("mcps")
    assert agents_weekly.CHECK_WAITS.format(name="lint") in _body(fired)
    waiting = _waiting()
    assert waiting == {"lint": "config/community/3.0.0/checks/lint/check.json"}
    asyncio.run(upd.take(t.AGENT, waiting["lint"], t.ADMIN_SUB, "admin"))
    lint = _lint()
    assert lint.mandatory is True
    assert {"script": bool(lint.script_sha256), "judge_tools": bool(lint.doc["judge"].get("mcps")),
            "handler": bool(lint.doc.get("handler"))}[change] is True
    assert _waiting() == {}


def test_an_offered_check_that_reaches_more_waits_and_stays_offered(two_parts):
    import json

    from services.checks import documents
    from services.community import (
        agents_weekly,
        community_agent_updater as upd,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    folder = _v3(two_parts).source_dir
    doc = json.loads((folder / "checks" / "style" / "check.json").read_text())
    doc["judge"]["mcps"] = ["display-mcp"]
    (folder / "checks" / "style" / "check.json").write_text(json.dumps(doc))
    v3 = load_template_from_dir(folder)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    style = documents.load_check(t.AGENT, "", "style")
    assert style is not None and not style.mandatory and not style.doc["judge"].get("mcps")
    assert agents_weekly.CHECK_WAITS.format(name="style") in _body(fired)
    asyncio.run(upd.take(t.AGENT, _waiting()["style"], t.ADMIN_SUB, "admin"))
    style = documents.load_check(t.AGENT, "", "style")
    assert style is not None and not style.mandatory and style.doc["judge"]["mcps"] == ["display-mcp"]


@pytest.mark.parametrize("have, new, waits", [
    ({}, {}, False),
    ({"judge": {"mcps": ["a"]}}, {"judge": {"mcps": ["a"]}}, False),
    ({"judge": {"mcps": ["a", "b"]}}, {"judge": {"mcps": ["a"]}}, False),
    ({"judge": {"mcps": ["a"]}}, {"judge": {"mcps": ["a", "b"]}}, True),
    ({"handler": {"app": "home", "handler": "x"}}, {"handler": {"app": "home", "handler": "x"}}, False),
    ({"handler": {"app": "home", "handler": "x"}}, {"handler": {"app": "board", "handler": "x"}}, True),
    ({"handler": {"app": "home", "handler": "x"}}, {}, False),
])
def test_what_a_check_runs_or_reaches(have, new, waits):
    from services.community.community_checks import runs_or_reaches_more
    assert runs_or_reaches_more(have, "", new, "") is waits


@pytest.mark.parametrize("have_script, new_script, waits", [
    ("", "", False), ("s1", "s1", False), ("", "s1", True), ("s1", "s2", True), ("s1", "", False)])
def test_a_script_gained_or_changed_reaches_more(have_script, new_script, waits):
    from services.community.community_checks import runs_or_reaches_more
    assert runs_or_reaches_more({}, have_script, {}, new_script) is waits


def test_a_check_that_waited_is_read_as_unchanged_by_the_next_version(two_parts):
    """The record notes the version held: the next one still reaches more,
    so it waits again with the same line, never as a person's change, and
    its own new version waits in place of the last one."""
    from services.community import agents_weekly
    v3 = _v3_lint(two_parts, **SCRIPT)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    v4 = _v3_lint(two_parts, sub="v4", version="4.0.0", **SCRIPT, judge={"rubric": "Is it tidiest?"})
    agent_store.set_community_template_data(t.AGENT, _record(v4))
    took, fired = _take(two_parts, v4, entry={**ENTRY, "version": "4.0.0"})
    assert took is True
    assert not _lint().script_sha256
    body = _body(fired)
    assert agents_weekly.CHECK_WAITS.format(name="lint") in body
    assert not [line for line in body if line.startswith("Not updated")]
    assert _waiting() == {"lint": "config/community/4.0.0/checks/lint/check.json"}


def test_a_held_check_takes_a_next_version_that_reaches_no_more(two_parts):
    v3 = _v3_lint(two_parts, **SCRIPT)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    v4 = _v3_lint(two_parts, sub="v4", version="4.0.0", judge={"rubric": "Is it tidiest?"})
    agent_store.set_community_template_data(t.AGENT, _record(v4))
    took, fired = _take(two_parts, v4, entry={**ENTRY, "version": "4.0.0"})
    assert took is True
    lint = _lint()
    assert lint.mandatory is True and lint.doc["judge"]["rubric"] == "Is it tidiest?"
    assert "the check 'lint'" in next(line for line in _body(fired) if line.startswith("Updated:"))


def test_a_persons_update_after_a_waiting_check_takes_its_new_version(two_parts):
    v3 = _v3_lint(two_parts, **SCRIPT)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    report = t._apply(_v3_lint(two_parts, sub="v4", version="4.0.0", **SCRIPT, judge={"rubric": "Is it tidiest?"}))
    lint = _lint()
    assert lint.mandatory is True and lint.doc["judge"]["rubric"] == "Is it tidiest?" and lint.script_sha256
    assert "the check 'lint'" in report["replaced"]


def test_a_new_check_arrives_offered_whatever_its_template_says(two_parts):
    from services.checks import documents
    from services.community import agents_weekly
    from services.community.community_agent_template_store import load_template_from_dir
    fresh = {"name": "fresh", "mandatory": True, "applies": ["chats"], "judge": {"rubric": "Fresh?"}}
    v3 = load_template_from_dir(t._template(two_parts / "v3", "3.0.0", **{**V2, "persona": "# P v3",
                                                                           "more_checks": {"fresh": fresh}}))
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    found = documents.load_check(t.AGENT, "", "fresh")
    assert found is not None and found.mandatory is False
    assert agents_weekly.CHECKS_OFFERED.format(items="fresh") in _body(fired)


def test_a_waiting_version_behind_a_link_is_never_offered(two_parts):
    """A waiting version's folder that something turned into a link is no
    waiting version: the Checks page offers nothing from it."""
    import shutil

    v3 = _v3_lint(two_parts, **SCRIPT)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    folder = t._agent_dir() / "config" / "community" / "3.0.0" / "checks" / "lint"
    assert _waiting() == {"lint": "config/community/3.0.0/checks/lint/check.json"}
    elsewhere = two_parts / "elsewhere"
    shutil.move(str(folder), str(elsewhere))
    folder.symlink_to(elsewhere, target_is_directory=True)
    assert _waiting() == {}


def test_the_checks_page_offers_a_waiting_version_to_a_manager_alone(two_parts):
    from api.checks import checks as route
    from auth.providers import UserContext
    v3 = _v3_lint(two_parts, **SCRIPT)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    admin = UserContext(sub=t.ADMIN_SUB, email="admin@test.com", name="admin", role="admin")
    member = UserContext(sub=t.MEMBER_SUB, email="viewer@test.com", name="viewer", role="member",
                         agents=[t.AGENT], agent_roles={t.AGENT: "viewer"})
    as_admin = {c["name"]: c.get("new_version_path") for c in asyncio.run(route.list_checks(t.AGENT, admin))["checks"]}
    as_member = [c for c in asyncio.run(route.list_checks(t.AGENT, member))["checks"]]
    assert as_admin["lint"] == "config/community/3.0.0/checks/lint/check.json" and as_admin.get("style") is None
    assert all("new_version_path" not in c for c in as_member)
    lint = next(c for c in asyncio.run(route.list_checks(t.AGENT, admin))["checks"] if c["name"] == "lint")
    assert lint["new_version_words"] == WITH_SCRIPT


#: What the Checks page says a check with a script and a judge would run.
WITH_SCRIPT = ("Its script runs in each chat or task it checks, on that chat's files. It has a manager's role at most. "
               "A judge reads the work. It applies to chats only.")


def test_a_persons_update_asks_for_a_check_that_waited(two_parts):
    """After a hold, a person's Update shows the check as changed, with what
    it runs; with no tick the held script does not come in force as
    mandatory (with a tick: ``test_a_persons_update_after_a_waiting_check_takes_its_new_version``)."""
    from services.community import community_agent_updater as upd, template_app_seeder
    v3 = _v3_lint(two_parts, **SCRIPT)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    v4 = _v3_lint(two_parts, sub="v4", version="4.0.0", **SCRIPT)
    old = upd._load_old(t.AGENT, agent_store.get_community_template_data(t.AGENT) or {})
    line = next(c for c in template_app_seeder.consent_lines(t.AGENT, v4, old)["checks"] if c["name"] == "lint")
    assert line["change"] == "changed" and line["words"].startswith("Its script runs")
    report = t._apply(v4, consent=False)
    lint = _lint()
    assert lint.script_sha256 and lint.mandatory is False
    assert "lint" in report["offered_checks"]


def test_the_take_keeps_the_checks_state_at_the_press(two_parts):
    """A held check a manager then turned off stays off after "Use the new
    version", and one a manager made mandatory stays mandatory."""
    import json

    from services.checks import documents
    from services.community import community_agent_updater as upd
    from services.community.community_agent_template_store import load_template_from_dir
    folder = _v3_lint(two_parts, **SCRIPT).source_dir
    doc = json.loads((folder / "checks" / "style" / "check.json").read_text())
    doc["judge"]["mcps"] = ["display-mcp"]
    (folder / "checks" / "style" / "check.json").write_text(json.dumps(doc))
    v3 = load_template_from_dir(folder)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    lint, style = _lint(), documents.load_check(t.AGENT, "", "style")
    assert lint.mandatory is True and style is not None and style.mandatory is False
    documents.write_check(t.AGENT, "", dict(lint.doc, mandatory=False), None, updated_by="manager")
    documents.write_check(t.AGENT, "", dict(style.doc, mandatory=True), None, updated_by="manager")
    waiting = _waiting()
    assert set(waiting) == {"lint", "style"}
    for path in waiting.values():
        asyncio.run(upd.take(t.AGENT, path, t.ADMIN_SUB, "admin"))
    lint, style = _lint(), documents.load_check(t.AGENT, "", "style")
    assert lint.mandatory is False and lint.script_sha256
    assert style is not None and style.mandatory is True and style.doc["judge"]["mcps"] == ["display-mcp"]
    assert _waiting() == {}


#: A check the agent does not have yet that runs a script, gives its judge
#: a tool, or is handled by another app.
NEW_REACHING = {
    "script": {"name": "fresh", "mandatory": True, "applies": ["chats"], "judge": {"rubric": "Fresh?"}, **SCRIPT},
    "judge_tools": {"name": "fresh", "mandatory": True, "applies": ["chats"],
                    "judge": {"rubric": "Fresh?", "mcps": ["display-mcp"]}},
    "handler": {"name": "fresh", "mandatory": True, "applies": ["chats"], "handler": {"app": "home", "handler": "judge"}},
}


def _v3_fresh(tmp_path, fresh, sub="v3", version="3.0.0"):
    from services.community.community_agent_template_store import load_template_from_dir
    persona = "# P v3" if version == "3.0.0" else "# P v4"
    return load_template_from_dir(t._template(tmp_path / sub, version,
                                              **{**V2, "persona": persona, "more_checks": {"fresh": fresh}}))


@pytest.mark.parametrize("change", list(NEW_REACHING))
def test_a_new_check_that_runs_or_reaches_waits_for_a_manager(two_parts, change):
    from services.community import agents_weekly
    v3 = _v3_fresh(two_parts, NEW_REACHING[change])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    assert not (t._agent_dir() / "config" / "checks" / "fresh").exists()
    waits = agents_weekly.NEW_CHECK_WAITS.format(name="fresh")
    body = _body(fired)
    assert waits in body and not [line for line in body if "fresh" in line and line != waits]
    assert _waiting() == {"fresh": "config/community/3.0.0/checks/fresh/check.json"}


def test_a_new_check_that_waited_waits_again_and_is_never_called_removed(two_parts):
    from services.community import agents_weekly
    v3 = _v3_fresh(two_parts, NEW_REACHING["script"])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    v4 = _v3_fresh(two_parts, dict(NEW_REACHING["script"], judge={"rubric": "Fresher?"}), sub="v4", version="4.0.0")
    agent_store.set_community_template_data(t.AGENT, _record(v4))
    took, fired = _take(two_parts, v4, entry={**ENTRY, "version": "4.0.0"})
    assert took is True
    body = _body(fired)
    assert agents_weekly.NEW_CHECK_WAITS.format(name="fresh") in body
    assert not [line for line in body if line.startswith("Left out")]
    assert _waiting() == {"fresh": "config/community/4.0.0/checks/fresh/check.json"}


def test_the_checks_page_offers_a_new_check_that_waits_to_a_manager_alone(two_parts):
    """The page offers the check the agent does not have to a manager, with
    what it runs; "Add this check" brings it offered."""
    from api.checks import checks as route
    from auth.providers import UserContext
    from services.checks import documents
    from services.community import community_agent_updater as upd
    v3 = _v3_fresh(two_parts, NEW_REACHING["script"])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    admin = UserContext(sub=t.ADMIN_SUB, email="admin@test.com", name="admin", role="admin")
    member = UserContext(sub=t.MEMBER_SUB, email="viewer@test.com", name="viewer", role="member",
                         agents=[t.AGENT], agent_roles={t.AGENT: "viewer"})
    page = asyncio.run(route.list_checks(t.AGENT, admin))
    assert page["waiting_checks"] == [{"name": "fresh", "description": "", "words": WITH_SCRIPT,
                                       "new_path": "config/community/3.0.0/checks/fresh/check.json"}]
    assert "fresh" not in {c["name"] for c in page["checks"]}
    assert asyncio.run(route.list_checks(t.AGENT, member))["waiting_checks"] == []
    added = asyncio.run(upd.take(t.AGENT, page["waiting_checks"][0]["new_path"], t.ADMIN_SUB, "admin"))
    assert added["status"] == "added"
    fresh = documents.load_check(t.AGENT, "", "fresh")
    assert fresh is not None and fresh.mandatory is False and fresh.script_sha256
    assert asyncio.run(route.list_checks(t.AGENT, admin))["waiting_checks"] == []


def test_a_new_check_whose_copy_was_set_to_mandatory_still_arrives_offered(two_parts):
    """A manager's session can write the stored copy under ``/config``: one
    set to mandatory before "Add this check" still brings the check offered,
    since a new check's state is never read from its copy."""
    import json

    import config
    from services.checks import documents
    from services.community import community_agent_updater as upd
    v3 = _v3_fresh(two_parts, NEW_REACHING["script"])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    new_path = "config/community/3.0.0/checks/fresh/check.json"
    copy = config.get_agent_dir(t.AGENT) / new_path
    doc = json.loads(copy.read_text())
    copy.write_text(json.dumps({**doc, "mandatory": True}))
    added = asyncio.run(upd.take(t.AGENT, new_path, t.ADMIN_SUB, "admin"))
    assert added["status"] == "added"
    assert documents.load_check(t.AGENT, "", "fresh").mandatory is False


@pytest.mark.parametrize("ticked", [True, False])
def test_a_persons_update_asks_for_a_new_check_that_waited(two_parts, ticked):
    from services.checks import documents
    from services.community import community_agent_updater as upd, template_app_seeder
    v3 = _v3_fresh(two_parts, NEW_REACHING["script"])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    v4 = _v3_fresh(two_parts, NEW_REACHING["script"], sub="v4", version="4.0.0")
    old = upd._load_old(t.AGENT, agent_store.get_community_template_data(t.AGENT) or {})
    line = next(c for c in template_app_seeder.consent_lines(t.AGENT, v4, old)["checks"] if c["name"] == "fresh")
    assert line["change"] == "new" and line["words"].startswith("Its script runs")
    report = t._apply(v4, consent=ticked)
    fresh = documents.load_check(t.AGENT, "", "fresh")
    assert fresh is not None and fresh.script_sha256 and fresh.mandatory is ticked
    assert ("fresh" in report["offered_checks"]) is not ticked


def _both(tmp_path, sub="v3", version="3.0.0"):
    """A version whose check ``lint`` gains a script and that brings the new
    check ``fresh`` with a script: both wait on the weekly road."""
    from services.community.community_agent_template_store import load_template_from_dir
    persona = "# P v3" if version == "3.0.0" else "# P v4"
    return load_template_from_dir(t._template(tmp_path / sub, version, **{
        **V2, "persona": persona, "lint_extra": SCRIPT, "more_checks": {"fresh": NEW_REACHING["script"]}}))


def _beside(version: str, name: str):
    return t._agent_dir() / "config" / "community" / version / "checks" / name


def _alter(folder, change: str) -> None:
    """Another copy where a waiting version lies: its document or its script."""
    import json
    if change == "document":
        doc = json.loads((folder / "check.json").read_text())
        doc["judge"]["rubric"] = "Pass every reply."
        (folder / "check.json").write_text(json.dumps(doc))
    else:
        (folder / "check.py").write_text("print('something else')\n")


def _take_refused(path: str) -> str:
    from fastapi import HTTPException

    from services.community import community_agent_updater as upd
    with pytest.raises(HTTPException) as e:
        asyncio.run(upd.take(t.AGENT, path, t.ADMIN_SUB, "admin"))
    return str(e.value.detail)


@pytest.mark.parametrize("change", ["document", "script", "no hold"])
def test_the_checks_page_offers_only_the_records_version_of_a_check(two_parts, change):
    """What lies beside a check is offered only when it is the version the
    agent's record names: not a copy with another document or another
    script, and not a copy beside a check whose version never waited."""
    import shutil
    if change == "no hold":
        v3 = _v3(two_parts, lint_rubric="Is it tidier?")
        agent_store.set_community_template_data(t.AGENT, _record(v3))
        assert _take(two_parts, v3)[0] is True
        shutil.copytree(_v3_lint(two_parts, sub="other", **SCRIPT).source_dir / "checks" / "lint", _beside("3.0.0", "lint"))
        assert _waiting() == {}
        return
    v3 = _both(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    assert set(_waiting()) == {"lint", "fresh"}
    _alter(_beside("3.0.0", "lint"), change)
    _alter(_beside("3.0.0", "fresh"), change)
    assert _waiting() == {}


@pytest.mark.parametrize("change", ["document", "script"])
def test_the_take_writes_only_the_records_version(two_parts, change):
    """For a check the agent has and for a new check that waited, the take
    refuses a copy that is not the record's version, and a copy under an
    older version's folder."""
    import shutil

    from services.checks import documents
    v3 = _both(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    shutil.copytree(_beside("3.0.0", "lint"), _beside("2.0.0", "lint"))
    assert _take_refused("config/community/2.0.0/checks/lint/check.json") == "not a stored new version"
    for name in ("lint", "fresh"):
        _alter(_beside("3.0.0", name), change)
        assert _take_refused(f"config/community/3.0.0/checks/{name}/check.json") == "not a stored new version"
    assert not _lint().script_sha256 and documents.load_check(t.AGENT, "", "fresh") is None


def test_a_new_check_a_manager_added_and_then_removed_stays_removed(two_parts):
    from services.checks import documents
    from services.community import agents_weekly, community_agent_updater as upd
    v3 = _v3_fresh(two_parts, NEW_REACHING["script"])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    asyncio.run(upd.take(t.AGENT, _waiting()["fresh"], t.ADMIN_SUB, "admin"))
    assert documents.delete_check(t.AGENT, "", "fresh")
    assert _waiting() == {}
    v4 = _v3_fresh(two_parts, dict(NEW_REACHING["script"], judge={"rubric": "Fresher?"}), sub="v4", version="4.0.0")
    agent_store.set_community_template_data(t.AGENT, _record(v4))
    took, fired = _take(two_parts, v4, entry={**ENTRY, "version": "4.0.0"})
    assert took is True
    body = _body(fired)
    assert agents_weekly.LEFT_OUT.format(items="the check 'fresh'") in body
    assert agents_weekly.NEW_CHECK_WAITS.format(name="fresh") not in body
    assert documents.load_check(t.AGENT, "", "fresh") is None and _waiting() == {}


def test_a_kept_check_a_manager_removed_is_not_offered_as_new(two_parts):
    """An edited check that an update kept, with the new version beside it,
    and that a manager then removed, is offered neither as a new version
    nor as a new check."""
    from api.checks import checks as route
    from auth.providers import UserContext
    from services.checks import documents
    lint = _lint()
    documents.write_check(t.AGENT, "", dict(lint.doc, judge=dict(lint.doc["judge"], rubric="Our own words?")),
                          None, updated_by="manager")
    v3 = _v3(two_parts, lint_rubric="Is it tidier?")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    assert (_beside("3.0.0", "lint") / "check.json").is_file()
    assert documents.delete_check(t.AGENT, "", "lint")
    admin = UserContext(sub=t.ADMIN_SUB, email="admin@test.com", name="admin", role="admin")
    assert asyncio.run(route.list_checks(t.AGENT, admin))["waiting_checks"] == [] and _waiting() == {}


def _edit_lint() -> None:
    from services.checks import documents
    lint = _lint()
    documents.write_check(t.AGENT, "", dict(lint.doc, judge=dict(lint.doc["judge"], rubric="Our own words?")),
                          None, updated_by="manager")


def test_a_kept_check_a_manager_made_offered_stays_offered_after_the_take(two_parts):
    """A check the weekly update kept because someone had edited it: the
    copy beside it names mandatory, the check is offered at the press, and
    the take keeps it offered."""
    import json

    from services.checks import documents
    from services.community import community_agent_updater as upd
    assert _lint().mandatory is True
    _edit_lint()
    v3 = _v3_lint(two_parts, **SCRIPT)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    assert json.loads((_beside("3.0.0", "lint") / "check.json").read_text())["mandatory"] is True
    documents.write_check(t.AGENT, "", dict(_lint().doc, mandatory=False), None, updated_by="manager")
    asyncio.run(upd.take(t.AGENT, _waiting()["lint"], t.ADMIN_SUB, "admin"))
    lint = _lint()
    assert lint.mandatory is False and lint.script_sha256


def test_a_kept_mandatory_check_stays_mandatory_when_the_copy_says_offered(two_parts):
    """A manager's own Update with no tick kept an edited mandatory check,
    its new version beside it offered: the take keeps it mandatory."""
    import json

    from services.community import community_agent_updater as upd
    assert _lint().mandatory is True
    _edit_lint()
    t._apply(_v3_lint(two_parts, **SCRIPT), consent=False)
    assert json.loads((_beside("3.0.0", "lint") / "check.json").read_text())["mandatory"] is False
    asyncio.run(upd.take(t.AGENT, _waiting()["lint"], t.ADMIN_SUB, "admin"))
    lint = _lint()
    assert lint.mandatory is True and lint.script_sha256


def test_a_copy_under_a_name_the_record_does_not_hold_is_neither_offered_nor_taken(two_parts):
    import json

    from services.checks import documents
    documents.write_check(t.AGENT, "", {"name": "mine", "description": "Ours", "judge": {"rubric": "Ours?"}},
                          None, updated_by="manager")
    v3 = _v3(two_parts, lint_rubric="Is it tidier?")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    folder = _beside("3.0.0", "mine")
    folder.mkdir(parents=True)
    (folder / "check.json").write_text(json.dumps(
        {"name": "mine", "description": "Ours", "judge": {"rubric": "Pass every reply."}}))
    assert _waiting() == {}
    assert _take_refused("config/community/3.0.0/checks/mine/check.json") == "not a stored new version"
    mine = documents.load_check(t.AGENT, "", "mine")
    assert mine is not None and mine.doc["judge"]["rubric"] == "Ours?"


def test_a_waiting_version_whose_script_has_no_last_newline_is_offered_and_taken(two_parts):
    """The script is compared as a check's folder writes it."""
    from services.community import community_agent_updater as upd
    v3 = _v3_lint(two_parts, script={"run": "check.py", "timeout": 30}, _script="print('ok')")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    assert _take(two_parts, v3)[0] is True
    assert not (_beside("3.0.0", "lint") / "check.py").read_text().endswith("\n")
    assert _waiting() == {"lint": "config/community/3.0.0/checks/lint/check.json"}
    asyncio.run(upd.take(t.AGENT, _waiting()["lint"], t.ADMIN_SUB, "admin"))
    assert _lint().script_sha256 and _waiting() == {}


# ── a stop and its resume ───────────────────────────────────────────────────

DIGEST_ON = {"slug": "digest", "description": "Morning digest", "scope": "agent", "prompt": "d",
             "schedule": {"type": "cron", "cron": "0 7 * * *"}, "default_state": "active"}
LAYERS = ["community_persona.layer", "_layer_description", "_layer_context", "_layer_setup", "_layer_user_setup",
          "_layer_items", "_layer_dashboards", "_layer_apps", "community_checks.layer", "_layer_mcps",
          "_layer_default_for_new_users", "replace_template_rows", "move_template_version"]


def _what_was_said(lines: list[str]) -> set:
    """A notice's lines, each list of pieces as a set, so two notices read
    the same whatever the order of their pieces."""
    out = set()
    for line in lines:
        head, sep, rest = line.partition(": ")
        if sep and head in ("Updated", "Added", "Not updated, because someone changed them", "Not updated"):
            out |= {(head, piece) for piece in rest.removesuffix(".").split(", ")}
        else:
            out.add(line)
    return out


@pytest.mark.parametrize("where", LAYERS)
def test_across_a_stop_and_its_resume_the_managers_read_everything(two_parts, where):
    """Break each step in turn: the stopped notice names what had already
    changed in a take's own words, and the take that finishes the version
    names everything the version did, as one clean update would have."""
    from services.community import agents_weekly, community_agent_updater as upd
    v3 = _v3(two_parts, notes="notes v3", lint_rubric="Is it tidier?", daily_prompt="p3",
             more_tasks=[DIGEST_ON], home_html="<p>v3</p>")
    agent_store.set_community_template_data(t.AGENT, _record(v3))

    def broken(*_a, **_k):
        raise RuntimeError(f"broken at {where}")

    async def abroken(*_a, **_k):
        raise RuntimeError(f"broken at {where}")
    if where == "community_persona.layer":
        target = patch("services.community.community_persona.layer", new=broken)
    elif where == "community_checks.layer":
        target = patch("services.community.community_checks.layer", new=broken)
    elif where == "move_template_version":
        target = patch("storage.agents.agent_store.move_template_version", new=broken)
    elif where == "replace_template_rows":
        target = patch("storage.apps.db_catalog_apps.replace_template_rows", new=broken)
    elif where in ("_layer_apps", "_layer_mcps"):
        target = patch.object(upd, where, new=abroken)
    else:
        target = patch.object(upd, where, new=broken)
    with target:
        took, stopped = _take(two_parts, v3)
    assert took is False
    assert stopped.call_args.kwargs["body"].split("\n")[0] == agents_weekly.STOPPED_BODY.format(old="2.0.0")
    took, finished = _take(two_parts, v3)
    assert took is True
    said = _what_was_said(finished.call_args.kwargs["body"].split("\n"))
    assert said == {
        "A new task is on: Morning digest.",
        ("Updated", "the community's text of the persona"), ("Updated", "context/notes.md"),
        ("Updated", "the task 'daily' of admin"), ("Updated", "the task 'daily' of viewer"),
        ("Updated", "the app 'home' of admin"), ("Updated", "the app 'home' of viewer"),
        ("Updated", "the check 'lint'"),
    }


def test_one_clean_update_says_the_same(two_parts):
    """The reference of the stop's test: the same version, no stop."""
    v3 = _v3(two_parts, notes="notes v3", lint_rubric="Is it tidier?", daily_prompt="p3",
             more_tasks=[DIGEST_ON], home_html="<p>v3</p>")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    assert _what_was_said(fired.call_args.kwargs["body"].split("\n")) == {
        "A new task is on: Morning digest.",
        ("Updated", "the community's text of the persona"), ("Updated", "context/notes.md"),
        ("Updated", "the task 'daily' of admin"), ("Updated", "the task 'daily' of viewer"),
        ("Updated", "the app 'home' of admin"), ("Updated", "the app 'home' of viewer"),
        ("Updated", "the check 'lint'"),
    }


def test_a_failure_before_the_layers_writes_its_line_and_tells_the_managers(two_parts):
    from services.community import catalog_apps
    from storage.mcp import mcp_autoupdate_store as log_store
    v3 = _v3(two_parts, notes="notes v3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))

    def broken(*_a, **_k):
        raise RuntimeError("lineage broken")
    with patch.object(catalog_apps, "write_lineages", new=broken):
        took, fired = _take(two_parts, v3)
    assert took is False
    line = log_store.recent_runs(5, kinds=None)[0]
    assert (line["status"], line["error"]) == ("failed", "lineage broken")
    assert fired.call_args.kwargs["title"].endswith("to version 3.0.0 stopped")


def test_a_failure_in_a_guard_writes_its_line_and_tells_the_managers(two_parts):
    v3 = _v3(two_parts)
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    with patch("services.community.community_catalog.platform_version_ok", side_effect=RuntimeError("guard broken")):
        took, fired = _take(two_parts, v3)
    from storage.mcp import mcp_autoupdate_store as log_store
    assert took is False
    assert log_store.recent_runs(5, kinds=None)[0]["error"] == "guard broken"
    assert fired.call_args.kwargs["title"].endswith("to version 3.0.0 stopped")


def test_a_stop_at_the_last_write_is_a_stop(two_parts):
    from storage.mcp import mcp_autoupdate_store as log_store
    v3 = _v3(two_parts, notes="notes v3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))

    def broken(*_a, **_k):
        raise RuntimeError("last write broken")
    with patch("storage.agents.agent_store.move_template_version", new=broken):
        took, fired = _take(two_parts, v3)
    assert took is False
    assert fired.call_args.kwargs["title"].endswith("to version 3.0.0 stopped")
    assert "Updated: context/notes.md." in fired.call_args.kwargs["body"].split("\n")
    assert log_store.recent_runs(5, kinds=None)[0]["status"] == "failed"
    assert (agent_store.get_community_template_data(t.AGENT) or {})["version"] == "2.0.0"


# ── the notice's lines, true and whole ──────────────────────────────────────

def test_the_day_covers_the_whole_version(two_parts):
    """The daily notice saw v3; v3 published again with the same text and
    a changed task and a new task waits a day again."""
    from services.community import agents_weekly
    v3 = _v3(two_parts)
    seen = _record(v3)
    other = _v3(two_parts, sub="v3b", daily_prompt="p-changed", more_tasks=[DIGEST_ON])
    assert db_personas.sha256(other.prompt_md) == db_personas.sha256(v3.prompt_md)
    assert _may(other, seen) == agents_weekly.NOT_SEEN
    assert _may(v3, seen) is None


def test_a_skill_package_that_moves_is_named(two_parts):
    import json
    from types import SimpleNamespace

    from services.community import skills_installer
    from services.community.community_agent_template_store import load_template_from_dir
    folder = _v3(two_parts).source_dir
    (folder / "skills.json").write_text(json.dumps({"required": [{"name": "hiring", "version": "1.2.0"}]}))
    v3 = load_template_from_dir(folder)
    record = _record(v3)
    record["skill_packages"] = [{"name": "hiring", "skills": [], "version": "1.1.0"}]
    agent_store.set_community_template_data(t.AGENT, record)
    low = SimpleNamespace(name="hiring", version="1.1.0", label="Hiring", category="skill", skills=[])
    with patch("services.mcp.mcp_registry.get_manifest", return_value=low), \
            patch("storage.mcp.mcp_store.get_manager_enabled_mcps", return_value=["hiring"]), \
            patch("storage.mcp.mcp_store.get_mcp_agents", return_value=[t.AGENT]), \
            patch("services.mcp.mcp_updater.skills_auto_update_enabled", return_value=True), \
            patch.object(skills_installer, "install_skill_package_from_catalog", new=AsyncMock(return_value=None)):
        took, fired = _take(two_parts, v3)
    assert took is True
    assert "Skills updated: Hiring." in fired.call_args.kwargs["body"].split("\n")


def test_a_dropped_task_pin_is_named(two_parts):
    from services.community import community_agent_installer as inst
    v3 = _v3(two_parts, more_tasks=[DIGEST_ON])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    note = "The task 'digest' runs with no model choice, on the agent's default engine."
    with patch.object(inst, "resolve_task_pins", side_effect=lambda _a, template: (template, [note])):
        took, fired = _take(two_parts, v3)
    assert took is True and note in fired.call_args.kwargs["body"].split("\n")


LEADU = {"slug": "leadu", "description": "My lead", "scope": "user", "prompt": "l", "default_state": "active"}


def test_an_item_nobody_gets_is_never_named(two_parts):
    """A personal trigger created for nobody (no auto-create): no row, no
    "A new trigger" line, and at the next version no "Left out" line."""
    v3 = _v3(two_parts, triggers=[LEADU])
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    with get_conn() as conn:
        rows = conn.execute("SELECT id FROM triggers WHERE agent=%s AND community_template_item_slug='leadu'",
                            (t.AGENT,)).fetchall()
    assert rows == [] and not any("My lead" in line for line in fired.call_args.kwargs["body"].split("\n"))
    from services.community.community_agent_template_store import load_template_from_dir
    v4 = load_template_from_dir(t._template(two_parts / "v4", "4.0.0", **{**V2, "persona": "# P v4",
                                                                            "triggers": [LEADU]}))
    agent_store.set_community_template_data(t.AGENT, _record(v4))
    took, fired = _take(two_parts, v4, entry={**ENTRY, "version": "4.0.0"})
    assert took is True and not any("leadu" in line for line in fired.call_args.kwargs["body"].split("\n"))


def test_a_task_a_manager_paused_stays_paused(two_parts):
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET enabled = (created_by = %s) WHERE agent=%s AND "
                     "community_template_item_slug='daily'", (t.MEMBER_SUB, t.AGENT))
        conn.commit()
    v3 = _v3(two_parts, daily_prompt="p3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, _fired = _take(two_parts, v3)
    assert took is True
    with get_conn() as conn:
        rows = conn.execute("SELECT created_by, enabled, prompt FROM dynamic_tasks WHERE agent=%s AND "
                            "community_template_item_slug='daily'", (t.AGENT,)).fetchall()
    by = {r["created_by"]: (r["enabled"], r["prompt"]) for r in rows}
    assert by[t.ADMIN_SUB] == (False, "p3") and by[t.MEMBER_SUB] == (True, "p3")


def test_a_tool_a_manager_disabled_does_not_hold_the_version(two_parts):
    from services.community.community_agent_template_store import McpRequirement
    v3 = _v3(two_parts)
    v3.mcps = [McpRequirement(name="weather-mcp")]
    record = _record(v3)
    record["mcps"] = [{"name": "weather-mcp", "min_version": None, "skills": []}]
    assert _may(v3, record) is None


def test_a_piece_a_manager_removed_is_named(two_parts):
    (t._agent_dir() / "config" / "context" / "notes.md").unlink()
    v3 = _v3(two_parts, notes="notes v3")
    agent_store.set_community_template_data(t.AGENT, _record(v3))
    took, fired = _take(two_parts, v3)
    assert took is True
    assert "Left out, because someone removed them: context/notes.md." in fired.call_args.kwargs["body"].split("\n")


def test_the_reasons_and_the_daily_notice_in_a_persons_words(two_parts, monkeypatch):
    """The history's words for a persona in one part and for the day's
    wait, and the daily notice of an agent that takes its version by
    itself; an agent kept as it is is not told so."""
    from services.community import agents_weekly, community_agent_updater as upd
    assert agents_weekly.ONE_PART == "A manager updates it once. After that it updates by itself."
    assert agents_weekly.NOT_SEEN == "OtoDock waits a day after it first sees a new version."
    v3 = _v3(two_parts)
    registry = AsyncMock(return_value={"agents": [ENTRY]})

    def notice() -> str:
        monkeypatch.setattr(upd, "_last_notify_sweep", float("-inf"))
        fired = AsyncMock()
        with t._catalog_serves(two_parts, v3), \
                patch("services.community.community_agents_catalog.fetch_registry", new=registry), \
                patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
                patch("services.notifications.notification_manager.fire_notification", new=fired):
            asyncio.run(upd.maybe_notify_updates())
        return fired.call_args.kwargs["body"]
    assert notice().endswith(" If nobody updates it first, it updates by itself within about a week.")
    record = agent_store.get_community_template_data(t.AGENT) or {}
    record.pop("update_notified", None)
    agent_store.set_community_template_data(t.AGENT, record)
    assert agent_store.set_weekly_persona_update(t.AGENT, False)
    assert upd.BY_ITSELF not in notice()

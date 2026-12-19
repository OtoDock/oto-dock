"""Per-scheduled-task model + engine override.

A schedule fires long after its creating session is gone, so unlike a
delegate's in-memory pin the choice has to PERSIST. Covers the whole round
trip: request → envelope validation → ``dynamic_tasks`` columns →
``_row_to_task`` → the config the run is actually built with → the chat row
billing reads from → the listing the dashboard renders.

Effort is deliberately NOT overridable — there is no override path for it
anywhere in the stack — so nothing here asserts one.

Run: cd proxy && python -m pytest tests/tasks/test_task_model_override.py -v
"""

import sys
import uuid

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import concurrency_scan
from core.execution_layer import ResumeVerdict
from tests._compute import COMPUTE, serve
from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

import config
from auth.providers import UserContext, get_current_user
from services.scheduler import scheduler
from storage import database as task_store
from storage.agents import agent_store
from storage.pg import get_conn

AGENT = "briefer"
# Enabled on the agent's layer in the stubbed registry below; the agent's own
# default stays MODEL_DEFAULT so "pinned" and "inherited" are distinguishable.
MODEL_DEFAULT = "claude-sonnet-5-5"
MODEL_STRONG = "claude-opus-5-5"


def _admin():
    return UserContext(
        sub="user-admin", email="admin@test.com", name="Admin User",
        role="admin", agents=[AGENT], agent_roles={AGENT: "manager"},
    )


@pytest.fixture
def client(temp_db, monkeypatch):
    """Tasks router + an agent with two enabled layers and a known model set."""
    from api.tasks import tasks as tasks_api
    from storage.billing import subscription_store

    agent_store.create_agent(AGENT, "Briefer", collaborative=True,
                             default_scope="user")
    agent_store.update_agent(
        AGENT,
        execution_path="claude-code-cli",
        execution_paths='["claude-code-cli", "direct-llm"]',
        default_model=MODEL_DEFAULT,
    )

    def _list_models(layer=None, **kw):
        if layer == "direct-llm":
            return [{"model_id": "hosted-mini", "enabled": True}]
        return [
            {"model_id": MODEL_DEFAULT, "enabled": True},
            {"model_id": MODEL_STRONG, "enabled": True},
            {"model_id": "claude-haiku-4-5", "enabled": False},
        ]

    monkeypatch.setattr(subscription_store, "list_models", _list_models)

    # Registration touches APScheduler; the row is what these tests care about.
    monkeypatch.setattr(scheduler, "_register_task", lambda task: None)

    app = FastAPI()
    app.include_router(tasks_api.router)

    async def _current_user():
        return _admin()

    app.dependency_overrides[get_current_user] = _current_user
    return TestClient(app)


def _create_scheduled(client, **overrides):
    body = {
        "name": "Daily briefing", "agent": AGENT, "prompt": "brief me",
        "schedule": "0 7 * * *", "scope": "user", "notification_mode": "none",
    }
    body.update(overrides)
    return client.post("/v1/tasks/scheduled", json=body)


def _create_one_time(client, **overrides):
    body = {
        "name": "One shot", "agent": AGENT, "prompt": "do it",
        "delay_seconds": 600, "scope": "user", "notification_mode": "none",
    }
    body.update(overrides)
    return client.post("/v1/tasks/one-time", json=body)


# ───────────────────────────────────────────────────────────────────────────
# Persistence — the half that did not exist before
# ───────────────────────────────────────────────────────────────────────────


class TestPersistence:
    def test_scheduled_task_persists_both_pins(self, client):
        r = _create_scheduled(client, model=MODEL_STRONG, layer="claude-code-cli")
        assert r.status_code == 200
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["override_model"] == MODEL_STRONG
        assert row["override_execution_path"] == "claude-code-cli"

    def test_one_time_task_persists_both_pins(self, client):
        r = _create_one_time(client, model=MODEL_STRONG, layer="claude-code-cli")
        assert r.status_code == 200
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["override_model"] == MODEL_STRONG
        assert row["override_execution_path"] == "claude-code-cli"

    def test_omitted_means_inherit(self, client):
        r = _create_scheduled(client)
        assert r.status_code == 200
        row = task_store.get_dynamic_task(r.json()["task_id"])
        # "" not NULL: every row spells inherit the same way.
        assert row["override_model"] == ""
        assert row["override_execution_path"] == ""

    def test_row_to_task_restores_pins(self, client):
        """The DB→runtime hop all 14 fire paths share."""
        r = _create_scheduled(client, model=MODEL_STRONG)
        row = task_store.get_dynamic_task(r.json()["task_id"])
        task = scheduler._row_to_task(row)
        assert task.override_model == MODEL_STRONG
        # Unset stays None (not "") so `override or default` reads uniformly.
        assert task.override_execution_path is None

    def test_row_to_task_normalises_empty_to_none(self, client):
        r = _create_scheduled(client)
        task = scheduler._row_to_task(
            task_store.get_dynamic_task(r.json()["task_id"]))
        assert task.override_model is None
        assert task.override_execution_path is None


# ───────────────────────────────────────────────────────────────────────────
# Validation — same envelope as delegate spawns
# ───────────────────────────────────────────────────────────────────────────


class TestValidation:
    def test_layer_outside_agent_envelope_400(self, client):
        r = _create_scheduled(client, layer="codex-cli")
        assert r.status_code == 400
        assert "is not turned on" in r.json()["detail"]

    def test_model_alone_is_accepted_where_an_allowed_engine_offers_it(self, client):
        # hosted-mini is enabled on direct-llm, not on the agent's primary:
        # the pin passes with no layer and the listing names direct-llm,
        # the engine the run takes (`engine_for_model`).
        r = _create_scheduled(client, model="hosted-mini")
        assert r.status_code == 200
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert (row["override_model"], row["override_execution_path"]) == ("hosted-mini", "")
        listed = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}[r.json()["task_id"]]
        assert (listed["effective_execution_path"], listed["effective_model_source"]) == ("direct-llm", "pinned")

    def test_model_no_allowed_engine_offers_400(self, client):
        r = _create_scheduled(client, model="m-nowhere")
        assert r.status_code == 400
        assert "not available on any execution layer" in r.json()["detail"]

    def test_model_valid_on_explicitly_chosen_layer(self, client):
        r = _create_scheduled(client, model="hosted-mini", layer="direct-llm")
        assert r.status_code == 200
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["override_execution_path"] == "direct-llm"

    def test_disabled_model_rejected(self, client):
        """Enabled-only, matching what the prompt roster advertises."""
        r = _create_scheduled(client, model="claude-haiku-4-5")
        assert r.status_code == 400

    def test_one_time_validates_too(self, client):
        assert _create_one_time(client, layer="codex-cli").status_code == 400

    def test_rejected_task_is_not_created(self, client):
        _create_scheduled(client, layer="codex-cli")
        assert task_store.list_dynamic_tasks(enabled_only=False) == []


class TestARetiredModel:
    """A model the start replaced, named after it (an agent's memory, a
    persona): the schedules API stores its successor, on create and on edit,
    and still refuses an unknown id."""

    @pytest.fixture(autouse=True)
    def _codex(self, client, monkeypatch):
        from storage.billing import subscription_store
        agent_store.update_agent(AGENT, execution_paths='["claude-code-cli", "codex-cli"]')
        listed = subscription_store.list_models
        monkeypatch.setattr(subscription_store, "list_models", lambda layer=None, **kw: (
            [{"model_id": "gpt-6.3-astra", "enabled": True}] if layer == "codex-cli" else listed(layer)))

    def test_create_stores_the_successor(self, client):
        for r in (_create_scheduled(client, model="gpt-6.2-astra", layer="codex-cli"),
                  _create_one_time(client, model="gpt-6.2-astra")):
            assert r.status_code == 200, r.text
            assert task_store.get_dynamic_task(r.json()["task_id"])["override_model"] == "gpt-6.3-astra"

    def test_edit_stores_the_successor(self, client):
        tid = _create_scheduled(client, layer="codex-cli").json()["task_id"]
        r = client.post(f"/v1/tasks/{tid}/edit", json={"model": "gpt-6.2-astra"})
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task(tid)["override_model"] == "gpt-6.3-astra"

    def test_an_unknown_id_is_still_refused(self, client):
        assert _create_scheduled(client, model="gpt-6.9-astra", layer="codex-cli").status_code == 400
        tid = _create_scheduled(client, layer="codex-cli").json()["task_id"]
        assert client.post(f"/v1/tasks/{tid}/edit", json={"model": "gpt-6.9-astra"}).status_code == 400
        assert task_store.get_dynamic_task(tid)["override_model"] == ""


# ───────────────────────────────────────────────────────────────────────────
# edit_task — retune or clear a LIVE schedule
# ───────────────────────────────────────────────────────────────────────────


class TestEdit:
    def test_editable_columns_whitelist_contains_both(self):
        """Missing here = the update silently no-ops (helper drops unknowns)."""
        from storage.automation.db_tasks import _EDITABLE_TASK_COLUMNS
        assert "override_model" in _EDITABLE_TASK_COLUMNS
        assert "override_execution_path" in _EDITABLE_TASK_COLUMNS

    def test_edit_pins_an_existing_task(self, client):
        tid = _create_scheduled(client).json()["task_id"]
        r = client.post(f"/v1/tasks/{tid}/edit", json={"model": MODEL_STRONG})
        assert r.status_code == 200
        assert task_store.get_dynamic_task(tid)["override_model"] == MODEL_STRONG

    def test_edit_clears_a_pin(self, client):
        tid = _create_scheduled(client, model=MODEL_STRONG).json()["task_id"]
        r = client.post(f"/v1/tasks/{tid}/edit", json={"model": ""})
        assert r.status_code == 200
        assert task_store.get_dynamic_task(tid)["override_model"] == ""

    def test_edit_validates_against_the_tasks_own_layer(self, client):
        """A model-only edit is checked against the layer the task already
        pins — not the agent's primary one."""
        tid = _create_scheduled(client, layer="direct-llm",
                                model="hosted-mini").json()["task_id"]
        # Valid on the agent's primary layer, NOT on this task's direct-llm.
        r = client.post(f"/v1/tasks/{tid}/edit", json={"model": MODEL_STRONG})
        assert r.status_code == 400
        assert task_store.get_dynamic_task(tid)["override_model"] == "hosted-mini"

    def test_edit_rejects_bad_layer(self, client):
        tid = _create_scheduled(client).json()["task_id"]
        assert client.post(f"/v1/tasks/{tid}/edit",
                           json={"layer": "codex-cli"}).status_code == 400

    def test_a_scheduled_fire_runs_the_edited_definition(self, client, monkeypatch):
        """An edit that leaves the timing alone does not re-register the
        job, which holds the definition it was registered with: the fire
        reads the row again."""
        import asyncio

        from services.scheduler import runner
        tid = _create_scheduled(client).json()["task_id"]
        registered = scheduler._row_to_task(task_store.get_dynamic_task(tid))
        assert client.post(f"/v1/tasks/{tid}/edit", json={
            "prompt": "brief me on the new thing", "model": MODEL_STRONG,
        }).status_code == 200
        fired: list = []

        async def _capture(task, trigger_type="scheduled", **kw):
            fired.append(task)
            return "run-x"
        monkeypatch.setattr(runner, "_execute_task", _capture)

        async def _fire():
            await runner._fire_task(registered)
            await asyncio.sleep(0)
        asyncio.run(_fire())
        assert fired[0].prompt == "brief me on the new thing"
        assert fired[0].override_model == MODEL_STRONG

    def test_edit_leaves_pins_alone_when_omitted(self, client):
        tid = _create_scheduled(client, model=MODEL_STRONG).json()["task_id"]
        r = client.post(f"/v1/tasks/{tid}/edit", json={"name": "Renamed"})
        assert r.status_code == 200
        row = task_store.get_dynamic_task(tid)
        assert row["name"] == "Renamed"
        assert row["override_model"] == MODEL_STRONG


# ───────────────────────────────────────────────────────────────────────────
# The pin actually reaches the run
# ───────────────────────────────────────────────────────────────────────────


class TestConsumption:
    def test_chat_row_is_stamped_with_the_override(self, client):
        """Billing reads the model off the chat row (stream_pump →
        usage_records), so the default here would mis-attribute the spend."""
        tid = _create_scheduled(client, model=MODEL_STRONG,
                                layer="claude-code-cli").json()["task_id"]
        task = scheduler._row_to_task(task_store.get_dynamic_task(tid))
        task_store.create_run("run-ov1", tid, AGENT, "scheduled", None, "x")
        chat_id = f"task-run-ov1-{uuid.uuid4().hex[:6]}"
        scheduler._create_task_chat_row(chat_id, "run-ov1", task)
        chat = task_store.get_chat(chat_id)
        assert chat["model"] == MODEL_STRONG
        assert chat["execution_path"] == "claude-code-cli"

    def test_a_model_pin_without_an_engine_pin_runs_where_the_model_is_offered(self, client, monkeypatch):
        """A model pin without a layer runs on the engine that offers the
        model: the creator's own engine first (the roster's `default`
        line), else another allowed engine. The unpinned sibling follows
        the person as before."""
        from services.engines import engine_resolution as er
        theirs = er.Resolution("direct-llm", "hosted-mini", er.REASON_USE,
                               ("claude-code-cli", "direct-llm"), ("claude-code-cli", "direct-llm"),
                               {"claude-code-cli": MODEL_DEFAULT, "direct-llm": "hosted-mini"})
        monkeypatch.setattr(er, "resolve_session_engine", lambda agent, sub: theirs)
        monkeypatch.setattr(er, "resolve_for_person", lambda row, holdings, catalog: theirs)
        strong = _create_scheduled(client, model=MODEL_STRONG).json()["task_id"]   # offered on claude-code-cli alone
        mini = _create_scheduled(client, model="hosted-mini").json()["task_id"]   # offered on the person's direct-llm
        unpinned = _create_scheduled(client).json()["task_id"]
        rows = {}
        for run, tid in (("run-mp1", strong), ("run-mp3", mini), ("run-mp2", unpinned)):
            task = scheduler._row_to_task(task_store.get_dynamic_task(tid))
            task_store.create_run(run, tid, AGENT, "scheduled", None, "x")
            chat_id = f"task-{run}-{uuid.uuid4().hex[:6]}"
            scheduler._create_task_chat_row(chat_id, run, task)
            rows[tid] = task_store.get_chat(chat_id)
        assert (rows[strong]["execution_path"], rows[strong]["model"]) == ("claude-code-cli", MODEL_STRONG)
        assert (rows[mini]["execution_path"], rows[mini]["model"]) == ("direct-llm", "hosted-mini")
        assert (rows[unpinned]["execution_path"], rows[unpinned]["model"]) == ("direct-llm", "hosted-mini")
        # The listing says the same for all three.
        listed = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
        assert (listed[strong]["effective_execution_path"], listed[strong]["effective_model"],
                listed[strong]["effective_model_source"]) == ("claude-code-cli", MODEL_STRONG, "pinned")
        assert (listed[mini]["effective_execution_path"], listed[mini]["effective_model"],
                listed[mini]["effective_model_source"]) == ("direct-llm", "hosted-mini", "pinned")
        assert (listed[unpinned]["effective_execution_path"], listed[unpinned]["effective_model"],
                listed[unpinned]["effective_model_source"]) == ("direct-llm", "hosted-mini", "your engine")

    def test_chat_row_is_stamped_with_the_agent_default(self, client):
        # An unpinned run whose creator holds nothing of their own: the
        # agent's default engine and its model, written on the row (the
        # builder reads them back; a re-warm follows them).
        tid = _create_scheduled(client).json()["task_id"]
        task = scheduler._row_to_task(task_store.get_dynamic_task(tid))
        task_store.create_run("run-ov2", tid, AGENT, "scheduled", None, "x")
        chat_id = f"task-run-ov2-{uuid.uuid4().hex[:6]}"
        scheduler._create_task_chat_row(chat_id, "run-ov2", task)
        chat = task_store.get_chat(chat_id)
        assert chat["model"] == MODEL_DEFAULT
        assert chat["execution_path"] == "claude-code-cli"


    def test_a_pin_written_after_the_boot_walk_runs_on_its_successor(self, client):
        """The walk rewrites pins at boot only; a retired id stored later (an
        old MCP call, a restore) runs on its successor, and the chat row and
        the session name the same model (one rule, so billing agrees)."""
        tid = _create_scheduled(client, model=MODEL_STRONG).json()["task_id"]
        with get_conn() as conn:
            conn.execute("UPDATE dynamic_tasks SET override_model = 'claude-opus-5' WHERE id = %s",
                         (tid,))
            conn.commit()
        task = scheduler._row_to_task(task_store.get_dynamic_task(tid))
        assert task.override_model == "claude-opus-5"
        task_store.create_run("run-ov3", tid, AGENT, "scheduled", None, "x")
        chat_id = f"task-run-ov3-{uuid.uuid4().hex[:6]}"
        scheduler._create_task_chat_row(chat_id, "run-ov3", task)
        assert task_store.get_chat(chat_id)["model"] == MODEL_STRONG
        assert config.resolve_run_model(AGENT, task.override_model,
                                        layer="claude-code-cli") == MODEL_STRONG
        listed = client.get("/v1/tasks").json()["tasks"][0]
        assert listed["effective_model"] == MODEL_STRONG and not listed["pin_warnings"]


# ───────────────────────────────────────────────────────────────────────────
# GET /v1/tasks — what both schedules pages render
# ───────────────────────────────────────────────────────────────────────────


class TestListing:
    @pytest.mark.parametrize(("chat_model", "want", "source"), [
        (MODEL_STRONG, MODEL_STRONG, "the chat's"), ("", "", "the chat's")])
    def test_a_chats_own_continuation_names_the_chats_model(self, client, chat_model, want, source):
        """A continuation wakes the chat's own session on the chat's model,
        whatever a pin or a default says: the listing names that model, or
        none when the chat has none."""
        cid = f"chat-cont-{uuid.uuid4().hex[:6]}"
        task_store.create_chat(cid, "user-admin", AGENT, model=chat_model)
        task_store.create_dynamic_task(
            f"dyn-{uuid.uuid4().hex[:8]}", AGENT, "wake", "carry on", "auto", "continuation",
            None, None, 600, 600, "user-admin", target_chat_id=cid, scope="user",
            notification_mode="none", override_model=MODEL_DEFAULT)
        t = next(t for t in client.get("/v1/tasks").json()["tasks"] if t.get("target_chat_id") == cid)
        assert (t["effective_model"], t["effective_model_source"]) == (want, source)
        assert t["effective_execution_path"] == "claude-code-cli"
        assert t["pin_warnings"] == []

    def test_effective_model_is_the_override(self, client):
        _create_scheduled(client, model=MODEL_STRONG)
        t = client.get("/v1/tasks").json()["tasks"][0]
        assert t["effective_model"] == MODEL_STRONG
        assert t["override_model"] == MODEL_STRONG

    def test_effective_model_falls_back_to_agent_default(self, client):
        _create_scheduled(client)
        t = client.get("/v1/tasks").json()["tasks"][0]
        assert t["effective_model"] == MODEL_DEFAULT
        # The raw pin stays empty — that's what dims the chip.
        assert not t["override_model"]

    def test_effective_execution_path(self, client):
        _create_scheduled(client, layer="direct-llm", model="hosted-mini")
        t = client.get("/v1/tasks").json()["tasks"][0]
        assert t["effective_execution_path"] == "direct-llm"
        assert t["override_execution_path"] == "direct-llm"

    def test_unresolvable_default_is_empty_not_an_error(self, client, monkeypatch):
        """resolve_agent_model raises on an install with nothing enabled — the
        listing must still render, with no model claim at all."""
        import config as app_config
        _create_scheduled(client)

        def _boom(agent, layer=None):
            raise RuntimeError("no enabled model")

        monkeypatch.setattr(app_config, "resolve_agent_model", _boom)
        r = client.get("/v1/tasks")
        assert r.status_code == 200
        assert r.json()["tasks"][0]["effective_model"] == ""

    def test_layer_pin_without_model_resolves_the_layer_default(self, client):
        """The runner resolves the default WITH the pinned engine: an agent
        default the engine does not serve is skipped for the engine's own
        first choice, and the listing must say the same."""
        _create_scheduled(client, layer="direct-llm")
        t = client.get("/v1/tasks").json()["tasks"][0]
        assert t["effective_execution_path"] == "direct-llm"
        assert t["effective_model"] == "hosted-mini"
        assert t["effective_model_source"] == "layer default"

    def test_app_handler_rows_claim_no_model(self, client):
        task_store.create_dynamic_task(
            "app-kanban-republish", AGENT, "Kanban: republish", "", "cli", "app",
            "0 6 * * 1-5", None, None, 600, "user-admin", scope="agent",
            app_id="app-1", app_handler="republish",
        )
        rows = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
        row = rows["app-kanban-republish"]
        assert row["effective_model"] == "" and row["effective_model_tier"] is None
        one = client.get("/v1/tasks/app-kanban-republish").json()
        assert one["effective_model"] == "" and one["triggers"] == []

    def test_a_one_shot_past_its_time_with_nothing_to_run_it_will_not_fire(
            self, client, monkeypatch):
        """A one-shot whose time passed with no job left and no fire of it
        under way can no longer fire by itself: the listing and the read say
        so beside ``enabled``. A row still due, a row with its job, a fire
        under way or held, a fired row, a paused row, a recurring row and the
        standalone scheduler's rows are not that."""
        from datetime import datetime, timedelta, timezone

        from services.scheduler import shared
        tid = _create_one_time(client).json()["task_id"]

        def listed():
            return {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}[tid]

        assert listed()["will_not_fire"] is False                       # due in ten minutes
        _set_row(tid, created_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
        assert listed()["will_not_fire"] is True
        assert client.get(f"/v1/tasks/{tid}").json()["will_not_fire"] is True
        with monkeypatch.context() as m:
            m.setattr(scheduler, "next_run_times", lambda: {tid: None})
            assert listed()["will_not_fire"] is False                   # its job is there
        shared._fires_under_way.add(tid)
        try:
            assert listed()["will_not_fire"] is False                   # its fire runs now
        finally:
            shared._fires_under_way.discard(tid)
        shared._held_wakes.append(tid)
        try:
            assert listed()["will_not_fire"] is False                   # held for a planned stop
        finally:
            shared._held_wakes.remove(tid)
        with monkeypatch.context() as m:
            m.setattr(config, "SCHEDULER_MODE", "standalone")
            assert listed()["will_not_fire"] is False
        _set_row(tid, fired=True)
        assert listed()["will_not_fire"] is False
        _set_row(tid, fired=False, enabled=False)
        assert listed()["will_not_fire"] is False
        recurring = _create_scheduled(client).json()["task_id"]
        rows = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
        assert rows[recurring]["will_not_fire"] is False

    def test_a_skipped_wake_is_counted_on_its_row(self, client):
        """A recurring wake skipped because its chat had not taken the previous
        one says how many times in a row, on the listing and on the read."""
        from services.scheduler import firing
        tid = _create_scheduled(client).json()["task_id"]
        assert client.get(f"/v1/tasks/{tid}").json()["wake_skips"] == 0
        firing._continuation_skip_counts[tid] = 3
        try:
            assert client.get("/v1/tasks").json()["tasks"][0]["wake_skips"] == 3
            assert client.get(f"/v1/tasks/{tid}").json()["wake_skips"] == 3
        finally:
            firing._continuation_skip_counts.pop(tid, None)

    def test_a_scheduled_fire_is_under_way_until_its_execution_returns(self, client, monkeypatch):
        """From the job's call until its execution returns, the row's fire is
        under way (APScheduler removed a one-shot's job before the call): the
        listing never calls it a row that will not fire. A fire of a paused
        row leaves no mark."""
        import asyncio

        from services.scheduler import runner, shared
        tid = _create_one_time(client).json()["task_id"]
        paused = _create_one_time(client).json()["task_id"]
        task_store.set_dynamic_task_enabled(paused, False)
        seen: list = []

        async def _execute(task, trigger_type="scheduled", **kw):
            seen.append(task.id in shared._fires_under_way)
            return "run-x"
        monkeypatch.setattr(runner, "_execute_task", _execute)

        async def _fire():
            for one in (tid, paused):
                await runner._fire_task(scheduler._row_to_task(task_store.get_dynamic_task(one)))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        asyncio.run(_fire())
        assert seen == [True]
        assert tid not in shared._fires_under_way and paused not in shared._fires_under_way

    def test_tier_and_source_ride_along(self, client):
        _create_scheduled(client, model=MODEL_STRONG)
        t = client.get("/v1/tasks").json()["tasks"][0]
        assert t["effective_model_source"] == "pinned"
        assert t["effective_model_tier"] == 2 and t["tier_label"] == "strong"
        assert t["pin_warnings"] == []


# ───────────────────────────────────────────────────────────────────────────
# GET /v1/tasks/{task_id} — the full definition an agent reads back
# ───────────────────────────────────────────────────────────────────────────


# ───────────────────────────────────────────────────────────────────────────
# The task's permission mode: Don't Ask (the default) or Auto
# ───────────────────────────────────────────────────────────────────────────


class TestPermissionMode:
    def test_auto_round_trips_from_the_request_to_the_run(self, client):
        from core.permission_modes import task_run_mode
        r = _create_scheduled(client, permission_mode="autoReview")
        assert r.status_code == 200, r.text
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["permission_mode"] == "autoReview"
        task = scheduler._row_to_task(row)
        assert task.permission_mode == "autoReview"
        assert task_run_mode(task) == "autoReview"
        assert client.get("/v1/tasks").json()["tasks"][0]["permission_mode"] == "autoReview"

    @pytest.mark.parametrize("extra", [{}, {"permission_mode": "dontAsk"}])
    def test_dont_ask_is_the_default_and_runs_unattended(self, client, extra):
        from core.permission_modes import task_run_mode
        r = _create_one_time(client, **extra)
        assert r.status_code == 200, r.text
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["permission_mode"] == ""          # every row spells Don't Ask the same way
        assert task_run_mode(scheduler._row_to_task(row)) == "auto"
        assert client.get("/v1/tasks").json()["tasks"][0]["permission_mode"] == "dontAsk"

    def test_an_engine_with_no_review_of_its_own_refuses_auto(self, client):
        r = _create_scheduled(client, layer="direct-llm", model="hosted-mini",
                              permission_mode="autoReview")
        assert r.status_code == 400
        assert "Auto needs an engine with its own review" in r.json()["detail"]
        assert client.get("/v1/tasks").json()["tasks"] == []

    def test_only_the_two_task_modes_are_accepted(self, client):
        for mode in ("ask", "plan", "auto"):
            assert _create_scheduled(client, permission_mode=mode).status_code == 422, mode

    def test_an_edit_moves_the_mode_both_ways(self, client):
        tid = _create_scheduled(client).json()["task_id"]
        assert client.post(f"/v1/tasks/{tid}/edit", json={"permission_mode": "autoReview"}).status_code == 200
        assert task_store.get_dynamic_task(tid)["permission_mode"] == "autoReview"
        assert client.post(f"/v1/tasks/{tid}/edit", json={"name": "Renamed"}).status_code == 200
        assert task_store.get_dynamic_task(tid)["permission_mode"] == "autoReview"
        assert client.post(f"/v1/tasks/{tid}/edit", json={"permission_mode": "dontAsk"}).status_code == 200
        assert task_store.get_dynamic_task(tid)["permission_mode"] == ""
        # The task's own engine decides: pinned to Direct LLM, Auto is refused.
        assert client.post(f"/v1/tasks/{tid}/edit", json={
            "layer": "direct-llm", "model": "hosted-mini"}).status_code == 200
        r = client.post(f"/v1/tasks/{tid}/edit", json={"permission_mode": "autoReview"})
        assert r.status_code == 400

    def test_moving_an_auto_task_to_an_engine_without_review_is_refused(self, client):
        tid = _create_scheduled(client, permission_mode="autoReview").json()["task_id"]
        r = client.post(f"/v1/tasks/{tid}/edit", json={"layer": "direct-llm", "model": "hosted-mini"})
        assert r.status_code == 400
        row = task_store.get_dynamic_task(tid)
        assert (row["override_execution_path"], row["permission_mode"]) == ("", "autoReview")
        # Back to Don't Ask in the same edit: allowed.
        r = client.post(f"/v1/tasks/{tid}/edit", json={
            "layer": "direct-llm", "model": "hosted-mini", "permission_mode": "dontAsk"})
        assert r.status_code == 200
        assert task_store.get_dynamic_task(tid)["permission_mode"] == ""


def _set_row(task_id: str, **cols):
    from storage.database import get_conn
    sets = ", ".join(f"{k} = %s" for k in cols)
    with get_conn() as conn:
        conn.execute(f"UPDATE dynamic_tasks SET {sets} WHERE id = %s",
                     [*cols.values(), task_id])
        conn.commit()


class TestGetTask:
    def test_returns_the_definition_with_prompt_and_model(self, client):
        r = _create_scheduled(client, model=MODEL_STRONG)
        tid = r.json()["task_id"]
        t = client.get(f"/v1/tasks/{tid}").json()
        assert t["id"] == tid and t["prompt"] == "brief me"
        assert t["schedule"] == "0 7 * * *" and t["notification_mode"] == "none"
        assert t["effective_model"] == MODEL_STRONG
        assert t["effective_model_source"] == "pinned"
        assert t["run_count"] == 0 and t["fired"] is False
        assert t["triggers"] == [] and t["pin_warnings"] == []
        assert t["can_run"] is True

    def test_pin_warnings_name_a_disabled_model_and_a_dropped_engine(self, client, monkeypatch):
        from storage.billing import subscription_store
        r = _create_scheduled(client, model="hosted-mini", layer="direct-llm")
        assert r.status_code == 200, r.text
        tid = r.json()["task_id"]
        # After the fact the admin disabled the model and removed the engine.
        monkeypatch.setattr(subscription_store, "list_models",
                            lambda layer=None, **kw: [{"model_id": "hosted-mini", "enabled": False}])
        agent_store.update_agent(AGENT, execution_paths='["claude-code-cli"]')
        t = client.get(f"/v1/tasks/{tid}").json()
        assert any("disabled" in w for w in t["pin_warnings"])
        assert any("not enabled for this agent" in w for w in t["pin_warnings"])

    def test_the_pool_pin_warning_follows_who_pays_not_the_scope(self, client, monkeypatch):
        """A pinned engine the shared subscriptions lack warns only for a
        task they pay for (``core/config/spender.py``): a person's own task
        on a Shared-only agent is theirs to pay no more."""
        from services.engines import subscription_pool
        monkeypatch.setattr(subscription_pool, "layer_platform_configured", lambda layer: False)
        tid = _create_scheduled(client, layer="claude-code-cli").json()["task_id"]
        warned = lambda: any("subscription for the agent's own runs" in w
                             for w in client.get(f"/v1/tasks/{tid}").json()["pin_warnings"])
        assert not warned()                                   # a person pays for their own task
        monkeypatch.setattr("core.config.spender.is_shared_only", lambda agent: True)
        assert warned()                                       # on a Shared-only agent the pool pays

    def test_a_task_its_creator_cannot_run_carries_the_refusals_sentence(self, client, monkeypatch):
        from services.engines import subscription_pool
        monkeypatch.setattr(subscription_pool, "user_can_run", lambda layer, sub, **kw: False)
        monkeypatch.setattr(subscription_pool, "user_scope_block_reason", lambda layer, sub, **kw: "auth_off")
        tid = _create_scheduled(client).json()["task_id"]
        t = client.get(f"/v1/tasks/{tid}").json()
        assert t["engine_notice"] == "This runs on an AI engine you have not connected yet."

    def test_no_notice_when_the_creator_can_run_it(self, client, monkeypatch):
        from services.engines import subscription_pool
        monkeypatch.setattr(subscription_pool, "user_can_run", lambda layer, sub, **kw: True)
        tid = _create_scheduled(client).json()["task_id"]
        assert client.get(f"/v1/tasks/{tid}").json()["engine_notice"] == ""

    def test_no_notice_on_an_agent_scope_task_or_a_shared_only_agent(self, client, monkeypatch):
        from services.engines import subscription_pool
        monkeypatch.setattr(subscription_pool, "user_can_run", lambda layer, sub, **kw: False)
        monkeypatch.setattr(subscription_pool, "user_scope_block_reason", lambda layer, sub, **kw: "auth_off")
        tid = _create_scheduled(client).json()["task_id"]
        _set_row(tid, scope="agent")
        assert client.get(f"/v1/tasks/{tid}").json()["engine_notice"] == ""
        _set_row(tid, scope="user")
        monkeypatch.setattr("core.session.visibility.is_shared_only", lambda agent: True)
        monkeypatch.setattr("core.config.spender.is_shared_only", lambda agent: True)
        assert client.get(f"/v1/tasks/{tid}").json()["engine_notice"] == ""

    def test_no_notice_to_anyone_but_its_creator(self, client, monkeypatch):
        from services.engines import subscription_pool
        monkeypatch.setattr(subscription_pool, "user_can_run", lambda layer, sub, **kw: False)
        monkeypatch.setattr(subscription_pool, "user_scope_block_reason", lambda layer, sub, **kw: "auth_off")
        tid = _create_scheduled(client).json()["task_id"]
        _set_row(tid, created_by="someone-else")
        assert client.get(f"/v1/tasks/{tid}?audit=true").json()["engine_notice"] == ""

    def test_missing_foreign_and_delegate_rows_are_404(self, client):
        assert client.get("/v1/tasks/dyn-nope").status_code == 404
        tid = _create_scheduled(client).json()["task_id"]
        _set_row(tid, created_by="someone-else")
        assert client.get(f"/v1/tasks/{tid}").status_code == 404
        # The admin audit view reads it, as the listing's audit view does.
        assert client.get(f"/v1/tasks/{tid}?audit=true").status_code == 200
        tid2 = _create_scheduled(client).json()["task_id"]
        _set_row(tid2, use_persistent=True)
        assert client.get(f"/v1/tasks/{tid2}").status_code == 404

    def test_trigger_type_row_lists_the_triggers_pointing_at_it(self, client):
        from storage.automation import trigger_store
        r = _create_one_time(client, task_type="trigger", delay_seconds=None)
        assert r.status_code == 200, r.text
        tid = r.json()["task_id"]
        trigger_store.create_trigger(
            slug="on-push", name="On push", scope="user", agent=AGENT,
            created_by="user-admin", task_id=tid, subscription_id=None,
        )
        t = client.get(f"/v1/tasks/{tid}").json()
        assert t["task_type"] == "trigger"
        (trig,) = t["triggers"]
        assert trig["name"] == "On push" and trig["slug"] == "on-push"
        assert trig["scope"] == "user" and trig["enabled"] is True
        assert trig["fired_count"] == 0

    def test_static_task_routes_still_win(self, client):
        # /v1/tasks/runs and /v1/tasks/stats are registered before the
        # parameterised route and must keep matching themselves.
        assert client.get("/v1/tasks/runs").status_code == 200
        assert client.get("/v1/tasks/stats").status_code == 200


class TestContinuedLaneModelChange:
    """A continue round that changed the worker's model
    (``respawn_for_model``, set by the delegation route) closes the chat's
    live session after its last lane gate, under the holding layer's session
    lock, and never rides the warm session — so the round resumes the
    conversation on the new model. A plain continue round keeps today's path."""

    SID = "44444444-4444-4444-8444-444444444444"
    CHAT = "worker-model-change"

    def _drive(self, monkeypatch, *, respawn: bool, live_model: str = MODEL_STRONG,
               terminal: bool = False, call_chat: bool = False) -> dict:
        import asyncio
        import contextlib
        from types import SimpleNamespace

        from core import concurrency
        from core.config import task_config_builder
        from core.session import session_manager, session_state
        from services.remote import remote_status
        from services.scheduler import interactive, lanes, runner, shared

        task_store.create_chat(self.CHAT, "user-admin", AGENT, "auto",
                               origin="delegated", model=MODEL_STRONG,
                               execution_path="claude-code-cli")
        task_store.update_chat(self.CHAT, session_id=self.SID)
        if call_chat:
            # A chat a call wrote for a person, whose row still names the
            # call's own session: the call's close failed.
            from storage.pg import get_conn
            with get_conn() as conn:
                conn.execute("UPDATE chats SET source_type = 'phone' WHERE id = %s", (self.CHAT,))
                conn.commit()
            session_state._sessions[self.SID] = {"client_type": "phone"}
        events: list = []
        seen: dict = {"events": events, "reuse": 0, "acquire": [], "slots": []}

        class _Holder:
            """The layer holding the chat's live session."""

            @contextlib.asynccontextmanager
            async def session_lock(self, sid):
                events.append(("lock", sid))
                yield
                events.append(("unlock", sid))

            async def close_session(self, sid):
                events.append(("close", sid))

            def record_of(self, sid):
                # The model the machine reports for the session it holds.
                return SimpleNamespace(model=live_model) if sid == self.SID else None

            async def is_session_alive(self, sid):
                # Its process is not there to ride: the round resumes it.
                return False

        _Holder.SID = self.SID
        holder = _Holder()
        monkeypatch.setattr(session_manager, "find_layer_for_session",
                            lambda sid: holder if sid == self.SID else None)

        class _Stop(Exception):
            pass

        class _RoundLayer:
            async def can_resume_session(self, sid, **kw):
                return ResumeVerdict.RESUMABLE

            async def start_session(self, sid, cfg):
                events.append(("start", sid, cfg.resume, cfg.model))
                raise _Stop("the test ends the round at the spawn")

            async def close_session(self, sid):
                events.append(("failure-close", sid))

        cfg = SimpleNamespace(placement_sub=None, execution_target="local", execution_path="claude-code-cli",
                              interactive=False, resume=False, extra_env={}, chat_id="",
                              subscription_id="", model=MODEL_STRONG)

        async def _cfg(agent, task_def, sid, **kw):
            return cfg

        async def _reuse(*a, **k):
            seen["reuse"] += 1
            return False

        async def _acquire(sid, kind, **kw):
            seen["acquire"].append((sid, kind, kw.get("blocking")))
            return concurrency.Admission(True)

        @contextlib.asynccontextmanager
        async def _instant_slot(session_id, target="", execution_path=None, ring_key=""):
            seen["slots"].append(session_id)
            yield concurrency.Admission(True)

        # The round's slot is taken on the compute machine that serves.
        serve(monkeypatch)
        monkeypatch.setattr(concurrency, "task_slot", _instant_slot)
        monkeypatch.setattr(concurrency, "acquire", _acquire)
        monkeypatch.setattr(task_config_builder, "build_task_agent_config", _cfg)
        monkeypatch.setattr(task_config_builder, "resolve_task_identity",
                            lambda *a, **k: task_config_builder.TaskIdentity(
                                "", "manager", "agent", None))
        monkeypatch.setattr(session_manager, "get_execution_layer",
                            lambda *a, **k: _RoundLayer())
        monkeypatch.setattr(remote_status, "resolve_execution_target",
                            lambda *a, **k: ("local", None))
        monkeypatch.setattr(lanes, "_try_reuse_warm_session", _reuse)
        monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
        if terminal:
            # A person opened the chat's terminal after the route's check.
            typed: list = []
            seen["typed"] = typed

            class _Hold:
                def release(self):
                    events.append(("hold-released",))

            async def _hold(chat_id):
                return _Hold()

            async def _lane_terminal(chat_id, task=None):
                term = SimpleNamespace(session_id=self.SID, queue_prompt=lambda *a, **k: typed.append(a))
                return interactive.LaneTerminal(term, "")
            monkeypatch.setattr(interactive, "hold_terminal", _hold)
            monkeypatch.setattr(interactive, "lane_terminal", _lane_terminal)

        task = shared.TaskDefinition(
            id="t-model-change", name="follow", agent=AGENT, prompt="go on",
            scope="agent", notification_mode="none", continue_session=self.SID,
            target_chat_id=self.CHAT, override_model=MODEL_STRONG,
            override_execution_path="claude-code-cli", respawn_for_model=respawn,
        )
        run_id = "run-model-change"
        task_store.create_run(run_id, task.id, task.agent, "manual", None, task.prompt,
                              "delegate", task.scope, None)
        shared._active_task_ids[task.id] = run_id
        try:
            asyncio.run(asyncio.wait_for(
                runner._run_task(run_id, self.SID, task, task.prompt, "manual", None, 1),
                timeout=30))
        finally:
            session_state._sessions.pop(self.SID, None)
            shared._active_task_ids.pop(task.id, None)
        return seen

    def test_a_model_change_round_closes_the_live_session_first(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch, respawn=True)
        # Closed under the holder's session lock, before the round's spawn,
        # which resumes the conversation on the new model.
        assert seen["events"][:4] == [
            ("lock", self.SID), ("close", self.SID), ("unlock", self.SID),
            ("start", self.SID, True, MODEL_STRONG),
        ]
        # Never the warm session. The round's slot is held under its run id
        # and counts the new process: the close releases the session's own
        # slot and none is taken back for it.
        assert seen["reuse"] == 0
        assert seen["slots"] == ["run-model-change"] and seen["acquire"] == []

    def test_a_plain_continue_round_keeps_the_live_session(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch, respawn=False)
        assert ("close", self.SID) not in seen["events"]
        assert seen["events"][0] == ("start", self.SID, True, MODEL_STRONG)
        assert seen["reuse"] == 1
        assert seen["acquire"] == []

    def test_a_round_into_a_chat_never_rides_a_calls_session_that_outlived_it(self, temp_db, monkeypatch):
        """A round a person delegates into a chat a call wrote for them, while
        the call's own session still lives, closes that session under the
        holder's lock and resumes the conversation in the chat's own."""
        seen = self._drive(monkeypatch, respawn=False, call_chat=True)
        assert seen["events"][:4] == [
            ("lock", self.SID), ("close", self.SID), ("unlock", self.SID),
            ("start", self.SID, True, MODEL_STRONG),
        ]
        assert seen["reuse"] == 0

    def test_a_live_session_on_another_model_is_closed_with_no_mark(self, temp_db, monkeypatch):
        """The route's mark is in memory: after a restart the round reads
        the live session's own model, and a session the machine kept on the
        old model is closed before the round resumes on the new one."""
        seen = self._drive(monkeypatch, respawn=False, live_model=MODEL_DEFAULT)
        assert seen["events"][:4] == [
            ("lock", self.SID), ("close", self.SID), ("unlock", self.SID),
            ("start", self.SID, True, MODEL_STRONG),
        ]
        assert seen["reuse"] == 0

    def test_a_terminal_opened_after_the_check_takes_nothing_of_the_round(
            self, temp_db, monkeypatch):
        from services.scheduler import lanes
        seen = self._drive(monkeypatch, respawn=True, terminal=True)
        assert seen["typed"] == []
        assert ("close", self.SID) not in seen["events"]
        assert not [e for e in seen["events"] if e[0] == "start"]
        assert ("hold-released",) in seen["events"]
        run = task_store.get_run("run-model-change")
        assert run["status"] == "failed" and lanes.MODEL_TERMINAL_OPEN in (run.get("error_message") or "")


def test_the_close_takes_the_slot_back_for_the_rounds_engine(monkeypatch):
    """A round whose slot is the session's own takes it back after the close
    sized as the round's start takes it: its engine, its MCP config, its
    ring."""
    import asyncio

    from core import concurrency
    from core.session import chat_rebuild, session_manager
    from services.scheduler import lanes
    taken: list = []

    async def _close(chat, **kw):
        return True

    async def _acquire(sid, kind, **kw):
        taken.append((sid, kind, kw))
        return concurrency.Admission(True)
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)
    monkeypatch.setattr(session_manager, "find_layer_for_session", lambda sid: object())
    monkeypatch.setattr(concurrency, "acquire", _acquire)
    closed = asyncio.run(lanes._close_for_model_change(
        "sid-own", "run-own", slot_target="local", execution_path="codex-cli",
        mcp_config_path="/configs/sid-own.json", ring_key="user-ben"))
    assert closed is True
    assert taken == [("sid-own", "task", {
        "target": "local", "execution_path": "codex-cli", "blocking": True,
        "mcp_config_path": "/configs/sid-own.json", "ring_key": "user-ben",
        "wait_s": concurrency_scan.task_wait_s()})]


class TestAFreshContinueRound:
    """A continue round whose conversation is gone (the resume probe answers
    FRESH) takes a new session id, and everything built for the old one is
    built again: the MCP config, ``OTO_SESSION_ID``, the meetings MCP's
    session. The first build's seat goes back once, the new build's is the
    one the failure path returns."""

    SID = "55555555-5555-4555-8555-555555555555"
    NEW_SID = "66666666-6666-4666-8666-666666666666"
    CHAT = "worker-fresh-round"

    def _drive(self, monkeypatch, *, second_build_fails: bool = False,
               verdict: ResumeVerdict = ResumeVerdict.FRESH, continue_session: str | None = SID,
               seed: str = "", until: str = "start") -> dict:
        """``until``: the round ends at its start, or at its turn once the
        start went (``seen["engine_prompt"]``). ``seed``: the chat's pending
        history seed before the round."""
        import asyncio
        import contextlib
        from types import SimpleNamespace

        from core import concurrency
        from core.config import config_builder, task_config_builder
        from core.session import session_closing, session_manager, session_state
        from services.remote import remote_status
        from services.scheduler import lanes, runner, shared, task_run

        task_store.create_chat(self.CHAT, "user-admin", AGENT, "auto",
                               origin="delegated", model=MODEL_STRONG,
                               execution_path="claude-code-cli")
        # A chat with no session to resume names none (a move on a summary).
        task_store.update_chat(self.CHAT, session_id=self.SID if continue_session else None,
                               pending_history_seed=seed)
        run_sid = continue_session or self.NEW_SID
        task_store.add_chat_message(self.CHAT, "user", "plan the launch")
        task_store.add_chat_message(self.CHAT, "assistant", "here is the plan")
        seen: dict = {"builds": [], "starts": [], "released": [], "opening": [], "slots_released": []}

        class _Stop(Exception):
            pass

        class _RoundLayer:
            async def can_resume_session(self, sid, **kw):
                return verdict

            async def prepare_resume(self, sid):
                seen["prepared"] = sid

            async def start_session(self, sid, cfg):
                seen["starts"].append((sid, cfg.extra_env.get("MEETINGS_MCP_SESSION_ID"),
                                       cfg.credential_env["OTO_SESSION_ID"], cfg.mcp_config_path))
                seen["resume_at_start"] = cfg.resume
                seen["released_before_start"] = list(seen["released"])
                if until == "start":
                    raise _Stop("the test ends the round at the spawn")

            async def close_session(self, sid):
                pass

        async def _turn(run):
            seen["engine_prompt"] = run.engine_prompt
            raise _Stop("the test ends the round at its turn")
        monkeypatch.setattr(task_run.TaskRun, "_drive_turn", _turn)
        monkeypatch.setattr(concurrency, "release_chat_slot", seen["slots_released"].append)

        async def _cfg(agent, task_def, sid, **kw):
            # The build runs as a start in flight of the id it builds for.
            seen["opening"].append(session_closing.any_start(sid))
            if second_build_fails and seen["builds"]:
                seen["builds"].append(sid)
                raise RuntimeError("the second build failed")
            seen["builds"].append(sid)
            return SimpleNamespace(
                placement_sub=None, execution_target="local", execution_path="claude-code-cli",
                interactive=False,
                resume=False, extra_env={}, chat_id="", subscription_id="sub-1", model=MODEL_STRONG,
                credential_env={"OTO_SESSION_ID": sid}, mcp_config_path=f"/configs/{sid}.json")

        @contextlib.asynccontextmanager
        async def _instant_slot(session_id, target="", execution_path=None, ring_key=""):
            yield concurrency.Admission(True)

        async def _reuse(*a, **k):
            return False

        # The round's slot is taken on the compute machine that serves.
        serve(monkeypatch)
        monkeypatch.setattr(concurrency, "task_slot", _instant_slot)
        monkeypatch.setattr(task_config_builder, "build_task_agent_config", _cfg)
        monkeypatch.setattr(task_config_builder, "resolve_task_identity",
                            lambda *a, **k: task_config_builder.TaskIdentity(
                                "", "manager", "agent", None))
        monkeypatch.setattr(session_manager, "get_execution_layer",
                            lambda *a, **k: _RoundLayer())
        monkeypatch.setattr(remote_status, "resolve_execution_target",
                            lambda *a, **k: ("local", None))
        monkeypatch.setattr(lanes, "_try_reuse_warm_session", _reuse)
        monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
        monkeypatch.setattr(config_builder, "release_config_seat",
                            lambda sid, cfg, **kw: seen["released"].append((sid, cfg.credential_env["OTO_SESSION_ID"])))

        task = shared.TaskDefinition(
            id="t-fresh-round", name="follow", agent=AGENT, prompt="go on",
            scope="agent", notification_mode="none", continue_session=continue_session,
            target_chat_id=self.CHAT,
        )
        run_id = "run-fresh-round"
        task_store.create_run(run_id, task.id, task.agent, "manual", None, task.prompt,
                              "delegate", task.scope, None)
        shared._active_task_ids[task.id] = run_id
        try:
            asyncio.run(asyncio.wait_for(
                runner._run_task(run_id, run_sid, task, task.prompt, "manual", None, 1),
                timeout=30))
        finally:
            for sid in seen["builds"]:
                session_state._sessions.pop(sid, None)
            shared._active_task_ids.pop(task.id, None)
        return seen

    def test_the_fresh_session_runs_on_a_config_built_for_it(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch)
        first, second = seen["builds"]
        assert first == self.SID and second != self.SID
        assert seen["starts"] == [(second, second, second, f"/configs/{second}.json")]
        # The first build's seat once, the second's on the failure path.
        assert seen["released"] == [(self.SID, self.SID), (second, second)]
        assert task_store.get_chat(self.CHAT)["session_id"] == second

    def test_a_resumable_round_keeps_the_config_it_built(self, temp_db, monkeypatch):
        """No FRESH verdict: one build, the session resumed on it, no seat
        returned before the start."""
        seen = self._drive(monkeypatch, verdict=ResumeVerdict.RESUMABLE)
        assert seen["builds"] == [self.SID]
        assert seen["starts"] == [(self.SID, self.SID, self.SID, f"/configs/{self.SID}.json")]
        assert seen["resume_at_start"] is True
        assert seen["released_before_start"] == []
        assert task_store.get_chat(self.CHAT)["session_id"] == self.SID

    def test_a_failed_rebuild_returns_no_seat_twice(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch, second_build_fails=True)
        assert seen["starts"] == []
        assert seen["released"] == [(self.SID, self.SID)]

    @staticmethod
    def _cards(chat_id: str) -> list[str]:
        import json
        return [json.loads(m["event_data"]).get("reason") for m in task_store.get_chat_messages(chat_id)
                if m["role"] == "event" and "session_reseeded" in (m.get("event_data") or "")]

    def test_the_fresh_rounds_first_prompt_carries_the_chats_history(self, temp_db, monkeypatch):
        """The dead session is settled by its owner: the chat's row names the
        new id and a seed, which the round's first prompt takes; the round's
        own row stays the delegator's words."""
        seen = self._drive(monkeypatch, until="drive")
        new = seen["builds"][1]
        assert seen["prepared"] == self.SID
        assert "plan the launch" in seen["engine_prompt"] and seen["engine_prompt"].endswith("go on")
        chat = task_store.get_chat(self.CHAT)
        assert chat["session_id"] == new and not chat["pending_history_seed"]
        assert self._cards(self.CHAT) == ["resume_failed"]
        rows = [m["content"] for m in task_store.get_chat_messages(self.CHAT) if m["role"] == "user"]
        assert rows == ["plan the launch", "go on"]

    def test_the_fresh_round_starts_its_new_id_before_it_builds_for_it(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch)
        assert seen["opening"] == [True, True]

    def test_the_fresh_round_keeps_the_slot_its_run_holds_under_the_dead_id(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch)
        assert self.SID not in seen["slots_released"]

    def test_a_seed_the_chat_held_is_the_one_its_fresh_round_takes(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch, seed="machine_removed:Laptop", until="drive")
        assert "plan the launch" in seen["engine_prompt"]
        assert self._cards(self.CHAT) == ["machine_removed"]

    def test_a_round_with_no_session_to_resume_takes_the_pending_seed(self, temp_db, monkeypatch):
        """A chat moved on a summary has no session: the round starts fresh,
        and its first prompt carries the digest the move left."""
        seen = self._drive(monkeypatch, continue_session=None, seed="machine_removed:Laptop",
                           until="drive")
        assert seen["builds"] == [self.NEW_SID]
        assert "plan the launch" in seen["engine_prompt"] and seen["engine_prompt"].endswith("go on")
        assert not task_store.get_chat(self.CHAT)["pending_history_seed"]
        rows = [m["content"] for m in task_store.get_chat_messages(self.CHAT) if m["role"] == "user"]
        assert rows == ["plan the launch", "go on"]

    def test_a_round_that_resumes_keeps_the_seed(self, temp_db, monkeypatch):
        seen = self._drive(monkeypatch, verdict=ResumeVerdict.RESUMABLE, seed="machine_removed:Laptop",
                           until="drive")
        assert seen["engine_prompt"] == "go on"
        assert task_store.get_chat(self.CHAT)["pending_history_seed"] == "machine_removed:Laptop"
        assert self._cards(self.CHAT) == []


class TestATerminalRoundsSeed:
    """A terminal round that resumes nothing keeps the chat's history digest
    for the terminal's first submit (a paste ahead of the first prompt),
    never on its launch line, and its first prompt stays the round's own."""

    def test_the_digest_waits_for_the_terminals_first_submit(self, temp_db, monkeypatch):
        import asyncio
        from types import SimpleNamespace

        from core.session import interactive_registry
        from services.scheduler import runner, shared, task_run
        chat = "chat-term-seed"
        task_store.create_chat(chat, "user-admin", AGENT, "auto", origin="delegated")
        task_store.update_chat(chat, pending_history_seed="machine_removed:Laptop")
        task_store.add_chat_message(chat, "user", "plan the launch")
        task_store.add_chat_message(chat, "assistant", "here is the plan")
        task = shared.TaskDefinition(id="t-term-seed", name="t", agent=AGENT, prompt="go on",
                                     scope="agent", notification_mode="none", target_chat_id=chat)
        run = task_run.TaskRun("run-term-seed", "sid-term-seed", task, "go on", "manual", None, 1,
                               None, None, "local")
        run.agent_cfg = SimpleNamespace(interactive=True, resume=False, execution_path="codex-cli",
                                        chat_id="", extra_env={}, interactive_first_prompt="")
        pasted: list[str] = []

        class _Terminal:
            def set_pending_seed(self, digest):
                pasted.append(digest)

        class _Layer:
            async def start_session(self, sid, cfg):
                interactive_registry._sessions[sid] = _Terminal()

        async def _prelude(prompt, run_tz, session_id):
            return prompt
        from core.session import session_state
        monkeypatch.setattr(runner, "_interactive_prelude", _prelude)
        monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
        run.layer = _Layer()

        async def _go():
            try:
                await run._prepare_interactive()
                await run._start_session()
            finally:
                if run.terminal_hold is not None:
                    run.terminal_hold.release()
                interactive_registry._sessions.pop("sid-term-seed", None)
                session_state._sessions.pop("sid-term-seed", None)
        asyncio.run(_go())
        assert run.first_prompt_in_argv is False and run.agent_cfg.interactive_first_prompt == ""
        assert run.engine_prompt == "go on"
        assert len(pasted) == 1 and "plan the launch" in pasted[0]
        assert not task_store.get_chat(chat)["pending_history_seed"]


class TestFireOfAGoneRow:
    def test_a_fire_of_a_deleted_or_paused_row_removes_the_job_and_runs_nothing(
            self, client, monkeypatch):
        """A row deleted in plain SQL (a removal cascade) or paused fires
        nothing: the job goes with it. Only a read that FAILED fires the
        registered definition."""
        import asyncio

        from services.scheduler import runner
        gone = scheduler._row_to_task(task_store.get_dynamic_task(
            _create_scheduled(client).json()["task_id"]))
        paused = scheduler._row_to_task(task_store.get_dynamic_task(
            _create_scheduled(client).json()["task_id"]))
        for t in (gone, paused):
            scheduler._register_task(t)
        task_store.delete_dynamic_task(gone.id)
        task_store.set_dynamic_task_enabled(paused.id, False)
        fired: list = []

        async def _capture(task, trigger_type="scheduled", **kw):
            fired.append(task.id)
            return "run-x"
        monkeypatch.setattr(runner, "_execute_task", _capture)

        async def _fire():
            await runner._fire_task(gone)
            await runner._fire_task(paused)
            await asyncio.sleep(0)
        asyncio.run(_fire())
        assert fired == []
        assert scheduler._scheduler.get_job(f"task_{gone.id}") is None
        assert scheduler._scheduler.get_job(f"task_{paused.id}") is None

        # A read that raised fires as registered (the job's own definition).
        def _boom(task_id):
            raise psycopg.OperationalError("db down")
        monkeypatch.setattr(task_store, "get_dynamic_task", _boom)
        asyncio.run(_fire())
        assert fired == [gone.id, paused.id]


# ───────────────────────────────────────────────────────────────────────────
# The task's machine (dynamic_tasks.target_machine): validated on write for
# the run person, shown in the views, decided again at every run
# ───────────────────────────────────────────────────────────────────────────


@pytest.fixture
def machines(client, monkeypatch):
    """Four paired machines, all online until a test takes one down: the
    viewer's own laptop, another member's laptop, an admin machine and the
    admin's own laptop. The viewer is an editor of the agent."""
    from services.remote import remote_status
    from storage import remote_store
    from storage.identity import db_users

    remote_store.create_remote_machine("m-own", "viewer-laptop", "user-viewer", pairing_scope="user")
    remote_store.create_remote_machine("m-other", "other-laptop", "user-viewer2", pairing_scope="user")
    remote_store.create_remote_machine("m-rack", "rack-1", "user-admin", pairing_scope="admin")
    remote_store.create_remote_machine("m-adm", "admin-laptop", "user-admin", pairing_scope="user")
    db_users.add_user_agent("user-viewer", AGENT, "editor", "user-admin")
    online = {"m-own", "m-other", "m-rack", "m-adm"}

    def _live(machine_id, machine=None):
        up = machine_id in online
        return {"state": "online" if up else "disconnected", "last_heartbeat_age_s": 1 if up else None,
                "last_seen_iso": "", "reachable": up}

    monkeypatch.setattr(remote_status, "get_live_machine_status", _live)
    return online


def _as(client, user):
    async def _current_user():
        return user
    client.app.dependency_overrides[get_current_user] = _current_user


def _viewer():
    return UserContext(sub="user-viewer", email="viewer@test.com", name="Viewer User",
                       role="member", agents=[AGENT], agent_roles={AGENT: "editor"})


def _edit(client, tid, **body):
    return client.post(f"/v1/tasks/{tid}/edit", json=body)


class TestTaskMachineOnWrite:
    def test_own_machine_is_stored_by_name_or_id(self, client, machines):
        _as(client, _viewer())
        r = _create_scheduled(client, machine="viewer-laptop")
        assert r.status_code == 200, r.text
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["target_machine"] == "m-own"
        assert scheduler._row_to_task(row).target_machine == "m-own"
        # By id, and offline now: the run falls back then, the write stands.
        machines.discard("m-own")
        r = _create_one_time(client, machine="m-own")
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task(r.json()["task_id"])["target_machine"] == "m-own"

    def test_omitted_and_default_store_the_agents_default(self, client, machines):
        for extra in ({}, {"machine": "default"}, {"machine": ""}):
            r = _create_scheduled(client, **extra)
            assert r.status_code == 200, r.text
            assert task_store.get_dynamic_task(r.json()["task_id"])["target_machine"] == ""

    def test_someone_elses_machine_is_refused(self, client, machines):
        _as(client, _viewer())
        r = _create_one_time(client, machine="other-laptop")
        assert r.status_code == 400
        detail = r.json()["detail"]
        assert detail.startswith("other-laptop is not a machine this work can run on.")
        assert "viewer-laptop" in detail and "rack-1" not in detail
        assert task_store.list_dynamic_tasks(enabled_only=False) == []

    def test_an_admin_machine_is_refused_for_a_non_admin(self, client, machines):
        _as(client, _viewer())
        assert _create_scheduled(client, machine="rack-1").status_code == 400

    def test_an_admin_picks_admin_machines_and_agent_work_never_runs_on_a_personal_one(
            self, client, machines):
        r = _create_scheduled(client, scope="agent", machine="rack-1")
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task(r.json()["task_id"])["target_machine"] == "m-rack"
        # Agent-scope runs have no person: never a personal machine, the
        # admin's own included.
        assert _create_scheduled(client, scope="agent", machine="admin-laptop").status_code == 400
        r = _create_scheduled(client, machine="admin-laptop")
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task(r.json()["task_id"])["target_machine"] == "m-adm"

    def test_a_caller_without_a_person_names_only_the_default(self, client, machines):
        from auth import roles
        _as(client, UserContext(sub="session:abc", email="", name="", role=roles.SERVICE,
                                is_api_key=True, agent=AGENT, session_id="abc"))
        r = _create_scheduled(client, scope="agent", machine="rack-1")
        assert r.status_code == 400
        assert r.json()["detail"].startswith("Only a person can pick a machine")
        r = _create_scheduled(client, scope="agent", machine="default")
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task(r.json()["task_id"])["target_machine"] == ""
        _as(client, UserContext(sub="api-key", email="", name="", role=roles.ADMIN, is_api_key=True))
        r = client.post("/v1/tasks/scheduled", headers={"X-Agent-Name": AGENT}, json={
            "name": "n", "agent": AGENT, "prompt": "p", "schedule": "0 7 * * *",
            "scope": "agent", "notification_mode": "none", "machine": "rack-1"})
        assert r.status_code == 400

    def test_edit_sets_keeps_and_clears_the_machine(self, client, machines):
        _as(client, _viewer())
        tid = _create_scheduled(client).json()["task_id"]
        assert _edit(client, tid, machine="viewer-laptop").status_code == 200
        assert task_store.get_dynamic_task(tid)["target_machine"] == "m-own"
        assert _edit(client, tid, name="Renamed").status_code == 200
        assert task_store.get_dynamic_task(tid)["target_machine"] == "m-own"
        assert _edit(client, tid, machine="other-laptop").status_code == 400
        assert task_store.get_dynamic_task(tid)["target_machine"] == "m-own"
        assert _edit(client, tid, machine="default").status_code == 200
        assert task_store.get_dynamic_task(tid)["target_machine"] == ""
        assert _edit(client, tid, machine="local").status_code == 200
        assert task_store.get_dynamic_task(tid)["target_machine"] == "local"
        assert _edit(client, tid, machine="").status_code == 200
        assert task_store.get_dynamic_task(tid)["target_machine"] == ""

    def test_an_agent_task_edit_follows_the_writers_authority(self, client, machines):
        _as(client, _viewer())
        tid = _create_scheduled(client, scope="agent").json()["task_id"]
        assert _edit(client, tid, machine="rack-1").status_code == 400
        _as(client, _admin())
        assert _edit(client, tid, machine="rack-1").status_code == 200
        assert task_store.get_dynamic_task(tid)["target_machine"] == "m-rack"

    def test_unpairing_the_machine_returns_its_tasks_to_the_default(self, client, machines):
        from storage import remote_store
        _as(client, _viewer())
        tid = _create_scheduled(client, machine="viewer-laptop").json()["task_id"]
        keep = _create_scheduled(client, machine="local").json()["task_id"]
        assert remote_store.delete_remote_machine("m-own")
        assert task_store.get_dynamic_task(tid)["target_machine"] == ""
        assert task_store.get_dynamic_task(keep)["target_machine"] == "local"

    def test_a_task_bound_to_a_chat_takes_no_machine(self, client, machines):
        tid = _create_scheduled(client).json()["task_id"]
        _set_row(tid, target_chat_id="chat-bound")
        r = _edit(client, tid, machine="admin-laptop")
        assert r.status_code == 400
        assert r.json()["detail"] == "This task runs in its chat, which keeps its own machine."
        assert _edit(client, tid, machine="default").status_code == 200


class TestTaskMachineViews:
    def test_the_views_name_the_machine_and_its_live_state(self, client, machines):
        _as(client, _viewer())
        tid = _create_scheduled(client, machine="viewer-laptop").json()["task_id"]
        machines.discard("m-own")
        listed = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
        one = client.get(f"/v1/tasks/{tid}").json()
        for t in (listed[tid], one):
            assert (t["target_machine"], t["target_machine_label"], t["target_machine_state"]) == (
                "m-own", "viewer-laptop", "disconnected")
        local = _create_scheduled(client, machine="local").json()["task_id"]
        plain = _create_scheduled(client).json()["task_id"]
        listed = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
        assert (listed[local]["target_machine_label"], listed[local]["target_machine_state"]) == (
            "OtoDock platform", "")
        assert (listed[plain]["target_machine"], listed[plain]["target_machine_label"],
                listed[plain]["target_machine_state"]) == ("", "", "")

    def test_the_runs_list_names_where_each_run_ran(self, client, machines):
        tid = _create_scheduled(client).json()["task_id"]
        task_store.create_run("run-m1", tid, AGENT, "scheduled", None, "x")
        task_store.create_run("run-m2", tid, AGENT, "scheduled", None, "x")
        task_store.update_run("run-m2", execution_target="m-rack")
        runs = {r["id"]: r for r in client.get("/v1/tasks/runs", params={"task_id": tid}).json()["runs"]}
        assert runs["run-m1"]["execution_target"] == "local"
        assert runs["run-m1"]["execution_target_label"] == "OtoDock platform"
        assert runs["run-m2"]["execution_target"] == "m-rack"
        assert runs["run-m2"]["execution_target_label"] == "rack-1"


def _viewer_identity():
    from core.config.task_config_builder import TaskIdentity
    return TaskIdentity(username="viewer", role="editor", scope="user", creds_user_sub="user-viewer")


def _agent_identity():
    from core.config.task_config_builder import TaskIdentity
    return TaskIdentity(username="", role="manager", scope="agent", creds_user_sub=None)


class TestTaskMachineAtRunTime:
    """``task_config_builder.task_target``: a judge's machine the guard
    passes, then the task's machine while the guard passes it and it is
    reachable, then the resolver; and the run's record of the outcome."""

    @staticmethod
    def _task(**kw):
        from services.scheduler import shared
        return shared.TaskDefinition(id="dyn-m", name="t", agent=AGENT, prompt="p",
                                     notification_mode="none", **kw)

    @pytest.fixture
    def resolver(self, monkeypatch):
        from services.remote import remote_status
        monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))

    def test_a_reachable_machine_the_guard_passes_takes_the_run(self, client, machines, resolver):
        from core.config import task_config_builder as tcb
        assert tcb.task_target(self._task(target_machine="m-own"), _viewer_identity()) == (
            "m-own", None, "")
        assert tcb.task_target(self._task(target_machine="local"), _viewer_identity()) == (
            "local", None, "")
        assert tcb.task_target(self._task(), _viewer_identity()) == ("local", None, "")
        # An admin machine runs a task with no person.
        assert tcb.task_target(self._task(target_machine="m-rack"), _agent_identity()).target == "m-rack"

    def test_an_offline_machine_gives_way_to_the_resolver(self, client, machines, resolver):
        from core.config import task_config_builder as tcb
        machines.discard("m-own")
        task = self._task(target_machine="m-own")
        assert tcb.task_target(task, _viewer_identity()) == (
            "local", tcb.FALLBACK_TASK_MACHINE, "viewer-laptop")
        assert tcb.task_machine_note(task, _viewer_identity(), "local") == (
            "viewer-laptop was offline, so this run used the OtoDock platform.")

    def test_a_machine_the_guard_refuses_gives_way_too(self, client, machines, resolver):
        from core.config import task_config_builder as tcb
        task = self._task(target_machine="m-own")
        # A run with no person never lands on a personal machine.
        assert tcb.task_target(task, _agent_identity()) == (
            "local", tcb.FALLBACK_TASK_MACHINE, "viewer-laptop")
        assert tcb.task_machine_note(task, _agent_identity(), "local") == (
            "viewer-laptop is not a machine this task may use now, so this run used the OtoDock platform.")
        # Nor does anyone's run while the platform turns personal machines off.
        task_store.set_platform_setting("allow_user_paired_machines", "0")
        assert tcb.task_target(task, _viewer_identity()).fallback_reason == tcb.FALLBACK_TASK_MACHINE

    def test_an_editors_task_runs_on_the_agents_machine_by_its_switch(self, client, machines, resolver):
        """A person below the owner tier runs a task on an admin machine
        only when it is the agent's own default and its admin let every role
        of its agents run there."""
        from core.config import task_config_builder as tcb
        from storage import remote_store
        task = self._task(target_machine="m-rack")
        assert tcb.task_target(task, _viewer_identity()).fallback_reason == tcb.FALLBACK_TASK_MACHINE
        remote_store.set_all_roles_run_here("m-rack", True)
        # Not the agent's default yet: another agent's machine stays refused.
        assert tcb.task_target(task, _viewer_identity()).fallback_reason == tcb.FALLBACK_TASK_MACHINE
        remote_store.set_agent_remote_target(AGENT, "m-rack", "user-admin")
        assert tcb.task_target(task, _viewer_identity()) == ("m-rack", None, "")
        machines.discard("m-rack")
        assert tcb.task_machine_note(task, _viewer_identity(), "local") == (
            "rack-1 was offline, so this run used the OtoDock platform.")

    def test_a_chat_worker_runs_as_the_agent_on_its_delegators_computer_and_waits_for_it(
            self, client, machines, resolver):
        """A chat-surface worker a person delegated may run as the agent on
        that person's own computer; offline, it waits for it (the round ends
        with the sentence, no move). A task-surface worker, a scheduled task
        and another person's worker keep no personal machine."""
        from core import placement
        from core.config import task_config_builder as tcb
        from services.scheduler import task_kinds
        worker = self._task(target_machine="m-own", task_type=task_kinds.DELEGATE, scope="agent",
                            target_chat_id=str(uuid.uuid4()), created_by="user-viewer")
        assert tcb.worker_machine_owner(worker) == "user-viewer"
        assert tcb.task_target(worker, _agent_identity()) == ("m-own", None, "")
        machines.discard("m-own")
        waiting = tcb.task_target(worker, _agent_identity())
        assert placement.is_offline_sentinel(waiting.target) and waiting.fallback_reason is None
        machines.add("m-own")
        for other in (
                self._task(task_type=task_kinds.DELEGATE, target_chat_id="task-run-x", created_by="user-viewer"),
                self._task(task_type=task_kinds.SCHEDULED, created_by="user-viewer"),
                self._task(task_type=task_kinds.DELEGATE, target_chat_id="c-1", created_by="pa")):
            assert tcb.worker_machine_owner(other) is None
        theirs = worker.model_copy(update={"created_by": "user-viewer2"})
        assert tcb.task_target(theirs, _agent_identity()).fallback_reason == tcb.FALLBACK_TASK_MACHINE

    def test_a_continue_round_runs_where_its_chats_session_is(self, client, machines, resolver):
        """A delegate's continue resumes its chat's session: its machine is
        read from the chat when the round starts (a move since the spawn is
        followed), and an offline one is waited for, never swapped for the
        default. A scheduled task naming a session keeps its own rule."""
        from core import placement
        from core.config import task_config_builder as tcb
        from services.scheduler import task_kinds
        sid, cid = str(uuid.uuid4()), str(uuid.uuid4())
        task_store.create_chat(cid, "user-viewer", AGENT, "auto", origin="delegated")
        task_store.update_chat(cid, session_id=sid, execution_target="m-rack")
        task = self._task(task_type=task_kinds.DELEGATE, scope="agent", target_chat_id=cid,
                          continue_session=sid, created_by="user-viewer")
        assert tcb.continues_in_chat(task)
        assert tcb.task_target(task, _agent_identity()) == ("m-rack", None, "")
        machines.discard("m-rack")
        waiting = tcb.task_target(task, _agent_identity())
        assert placement.is_offline_sentinel(waiting.target) and waiting.fallback_reason is None
        sched = self._task(task_type=task_kinds.SCHEDULED, continue_session=sid,
                           target_machine="m-rack", created_by="user-viewer")
        assert not tcb.continues_in_chat(sched)
        assert tcb.task_target(sched, _agent_identity()).fallback_reason == tcb.FALLBACK_TASK_MACHINE

    def test_a_continue_round_whose_machine_is_away_ends_with_the_workers_words(
            self, client, machines, monkeypatch):
        import asyncio as _asyncio
        from types import SimpleNamespace

        from core import placement
        from core.config import config_builder, task_config_builder as tcb
        from services.scheduler import task_kinds
        from services.scheduler.task_run import TaskRun
        sid, cid = str(uuid.uuid4()), str(uuid.uuid4())
        task_store.create_chat(cid, "user-viewer", AGENT, "auto", origin="delegated")

        async def _cfg(*a, **kw):
            return SimpleNamespace(execution_target=placement.offline_sentinel("m-rack"))
        monkeypatch.setattr(tcb, "build_task_agent_config", _cfg)
        monkeypatch.setattr(config_builder, "release_config_seat", lambda *a, **k: None)
        task = self._task(task_type=task_kinds.DELEGATE, scope="agent", target_chat_id=cid,
                          continue_session=sid, created_by="user-viewer")
        run = TaskRun("run-c", sid, task, "go", "delegate", None, 1, None, _agent_identity(), "")

        async def _built_and_placed():
            await run._build_config()
            await run._place_build()
        with pytest.raises(RuntimeError) as e:
            _asyncio.run(_built_and_placed())
        assert str(e.value) == ("rack-1 is offline, so this work cannot run there now. "
                                "Reconnect it, then continue the work.")

    def test_a_continue_its_guard_refuses_at_the_start_keeps_the_refusal(
            self, client, machines, resolver, monkeypatch):
        """A continue that passed the spawn but whose round's guard refuses its
        chat's machine when it starts (here its delegator lost the editor
        tier meanwhile) never starts fresh on the default: its round ends
        with the spawn's own sentence and the chat keeps its pin."""
        import asyncio as _asyncio
        from types import SimpleNamespace

        from core import placement
        from core.config import config_builder, task_config_builder as tcb
        from services.scheduler import task_kinds
        from services.scheduler.task_run import TaskRun
        from storage.identity import db_users
        sid, cid = str(uuid.uuid4()), str(uuid.uuid4())
        task_store.create_chat(cid, "user-viewer", AGENT, "auto", origin="delegated")
        task_store.update_chat(cid, session_id=sid, execution_target="m-own")
        task = self._task(task_type=task_kinds.DELEGATE, scope="agent", target_chat_id=cid,
                          continue_session=sid, created_by="user-viewer")
        assert tcb.task_target(task, _agent_identity()) == ("m-own", None, "")
        db_users.set_user_agent_role("user-viewer", AGENT, "contributor")
        chosen = tcb.task_target(task, _agent_identity())
        assert placement.offline_machine_of(chosen.target) == "m-own"
        assert (chosen.fallback_reason, chosen.wanted_label) == (tcb.FALLBACK_CONTINUE_REFUSED,
                                                                 "viewer-laptop")

        async def _cfg(*a, **kw):
            got = tcb.task_target(task, _agent_identity())
            return SimpleNamespace(execution_target=got.target, fallback_reason=got.fallback_reason)
        monkeypatch.setattr(tcb, "build_task_agent_config", _cfg)
        monkeypatch.setattr(config_builder, "release_config_seat", lambda *a, **k: None)
        run = TaskRun("run-r", sid, task, "go", "delegate", None, 1, None, _agent_identity(), "")

        async def _built_and_placed():
            await run._build_config()
            await run._place_build()
        with pytest.raises(RuntimeError) as e:
            _asyncio.run(_built_and_placed())
        assert str(e.value) == ("This chat runs on viewer-laptop, which this work can't use. "
                                "Move the chat, then continue it.")
        assert task_store.get_chat(cid)["execution_target"] == "m-own"

    def test_a_queued_round_leaves_the_computer_of_a_delegator_below_the_tier(
            self, client, machines, resolver):
        """A delegator moved below the editor tier, or removed, names no
        computer any more: the next round gives way to the agent's default,
        never waiting for or landing on their computer."""
        from core import placement
        from core.config import task_config_builder as tcb
        from services.scheduler import task_kinds
        from storage.identity import db_users
        worker = self._task(target_machine="m-own", task_type=task_kinds.DELEGATE, scope="agent",
                            target_chat_id=str(uuid.uuid4()), created_by="user-viewer")
        db_users.set_user_agent_role("user-viewer", AGENT, "contributor")
        assert tcb.worker_machine_owner(worker) is None
        chosen = tcb.task_target(worker, _agent_identity())
        assert chosen == ("local", tcb.FALLBACK_TASK_MACHINE, "viewer-laptop")
        machines.discard("m-own")
        assert not placement.is_offline_sentinel(tcb.task_target(worker, _agent_identity()).target)

    def test_a_worker_on_its_delegators_computer_meets_their_own_limit(
            self, client, machines, monkeypatch):
        """Its spend is the delegator's own account (``core/config/spender.py``):
        the delegator's own limit stops the round, on their computer and on
        the platform alike, and the agent's limit does not."""
        import asyncio as _asyncio

        from services.billing import usage_service
        from services.scheduler import runner, task_kinds
        monkeypatch.setattr(usage_service, "check_agent_limit", lambda a: {"allowed": False})
        monkeypatch.setattr(usage_service, "check_user_limit",
                            lambda sub, role: {"allowed": sub != "user-viewer"})
        worker = self._task(target_machine="m-own", task_type=task_kinds.DELEGATE, scope="agent",
                            target_chat_id=str(uuid.uuid4()), created_by="user-viewer",
                            spender_sub="user-viewer")
        for one in (worker, worker.model_copy(update={"target_machine": "m-rack"})):
            run_id = _asyncio.run(runner._execute_task(one, trigger_type="delegate"))
            row = task_store.get_run(run_id)
            assert (row["status"], row["error_message"]) == ("limit_exceeded", "User usage limit exceeded")

    def test_the_start_guard_judges_the_runs_own_person(self, client, machines):
        """An agent-scope task names nobody to the start guard, whoever made
        it: its creator's own computer refuses it. A chat worker names its
        delegator; every other session keeps its ``user_sub``."""
        from core.execution_layer import AgentConfig
        from core.remote.remote_session_start import placement_refuses

        def cfg(user_sub, placement_sub=None):
            return AgentConfig(agent_name=AGENT, user_sub=user_sub, placement_sub=placement_sub,
                               security_context=type("C", (), {"role": "manager"})())
        assert placement_refuses("m-own", cfg("user-viewer", ""))
        assert not placement_refuses("m-own", cfg("user-viewer", "user-viewer"))
        assert not placement_refuses("m-own", cfg("user-viewer"))
        assert placement_refuses("m-own", cfg("user-viewer2"))

    def test_the_runs_layer_takes_the_workers_delegator_as_its_person(self, client, monkeypatch):
        """The engine layer refuses a session of no person on a user-paired
        machine: a chat worker's run asks for its layer as its delegator
        (``placement_sub``), a scheduled agent-scope task as nobody."""
        import asyncio as _asyncio

        from core.execution_layer import AgentConfig
        from core.session import session_manager
        from services.scheduler import task_run as task_run_mod
        seen: list = []
        monkeypatch.setattr(session_manager, "get_execution_layer",
                            lambda agent, **kw: seen.append(kw["user_sub"]) or object())

        async def _noop(self):
            return None
        monkeypatch.setattr(task_run_mod.TaskRun, "_record_target", _noop)
        monkeypatch.setattr(task_store, "update_chat", lambda *a, **k: None)
        for placement_sub, expected in (("user-viewer", "user-viewer"), ("", None)):
            run = task_run_mod.TaskRun("run-x", "sess-x", self._task(), "p", "manual", None, 1, None,
                                       _agent_identity(), "")
            run.agent_cfg = AgentConfig(agent_name=AGENT, execution_target="m-own",
                                        execution_path="claude-code-cli", placement_sub=placement_sub)
            _asyncio.run(run._bind_layer())
            assert seen[-1] == expected

    def test_a_judges_machine_the_guard_refuses_falls_back_to_the_resolver(
            self, client, machines, resolver):
        from core.config import task_config_builder as tcb
        judge_task = self._task(execution_target_override="m-own", target_machine="m-rack")
        assert tcb.task_target(judge_task, _viewer_identity()) == ("m-own", None, "")
        # An agent-scope judge of a chat on a personal machine: the resolver.
        assert tcb.task_target(judge_task, _agent_identity()) == ("local", None, "")
        assert tcb.task_target(self._task(execution_target_override="local"),
                               _agent_identity()) == ("local", None, "")

    def test_the_run_records_where_it_ran_and_says_why_once(self, client, machines, monkeypatch):
        import asyncio
        import contextlib
        from types import SimpleNamespace

        from core import concurrency
        from core.config import config_builder, task_config_builder as tcb
        from core.session import session_manager, session_state
        from services.remote import remote_status
        from services.scheduler import runner, shared, task_run

        machines.discard("m-own")
        monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
        monkeypatch.setattr(tcb, "resolve_task_identity", lambda *a, **k: _viewer_identity())
        # The platform's place is served by a compute machine: the run that
        # gave way to it takes its slot there.
        serve(monkeypatch)
        slots: list = []

        @contextlib.asynccontextmanager
        async def _slot(session_id, target="", execution_path=None, ring_key=""):
            slots.append(target)
            yield concurrency.Admission(True)

        class _Stop(Exception):
            pass

        class _Layer:
            async def start_session(self, sid, cfg):
                raise _Stop("the test ends the run at the spawn")

            async def close_session(self, sid):
                pass

        async def _cfg(agent, task_def, sid, **kw):
            # The builder's own decision, as build_task_agent_config takes it.
            chosen = await asyncio.to_thread(tcb.task_target, task_def, _viewer_identity())
            return SimpleNamespace(
                execution_target=chosen.target, fallback_reason=chosen.fallback_reason,
                execution_path="claude-code-cli", interactive=False, resume=False, extra_env={},
                chat_id="", subscription_id="", model=MODEL_DEFAULT, credential_env={},
                mcp_config_path="")

        monkeypatch.setattr(concurrency, "task_slot", _slot)
        monkeypatch.setattr(tcb, "build_task_agent_config", _cfg)
        monkeypatch.setattr(session_manager, "get_execution_layer", lambda *a, **k: _Layer())
        monkeypatch.setattr(config_builder, "release_config_seat", lambda *a, **k: None)
        monkeypatch.setattr(session_state, "_save_sessions", lambda: None)

        task = shared.TaskDefinition(id="dyn-fb", name="fb", agent=AGENT, prompt="go",
                                     scope="user", created_by="user-viewer",
                                     notification_mode="none", target_machine="m-own")
        run_id, sid = "run-fb", "66666666-6666-4666-8666-666666666666"
        task_store.create_run(run_id, task.id, AGENT, "manual", None, task.prompt,
                              "one_time", "user", "user-viewer")
        shared._active_task_ids[task.id] = run_id
        try:
            asyncio.run(asyncio.wait_for(
                runner._run_task(run_id, sid, task, task.prompt, "manual", None, 1), timeout=30))
        finally:
            session_state._sessions.pop(sid, None)
            shared._active_task_ids.pop(task.id, None)
        assert slots == [COMPUTE["id"]]    # the slot counted where the run went
        assert task_store.get_run(run_id)["execution_target"] == "local"
        chat_id = task_store.get_run(run_id)["chat_id"]
        import json as _json
        notes = [_json.loads(m["event_data"]) for m in task_store.get_chat_messages(chat_id)
                 if m.get("event_type") == "system"]
        assert [(n["subtype"], n["message"]) for n in notes] == [(
            "machine_not_answering", "viewer-laptop was offline, so this run used the OtoDock platform.")]

        # A second bind of the same run (a fresh continue round) writes the
        # record again and no second line.
        run = task_run.TaskRun(run_id, sid, task, task.prompt, "manual", None, 1, None,
                               _viewer_identity(), "local")
        run.chat_id = chat_id
        run.agent_cfg = SimpleNamespace(placement_sub=None, execution_target="m-rack",
                                        fallback_reason=tcb.FALLBACK_TASK_MACHINE)

        async def _twice():
            await run._record_target()
            await run._record_target()
        from core.events import chat_writer
        chat_writer.reset_for_tests()      # the lanes of the first loop are gone
        asyncio.run(_twice())
        assert task_store.get_run(run_id)["execution_target"] == "m-rack"
        rows = [m for m in task_store.get_chat_messages(chat_id) if m.get("event_type") == "system"]
        assert len(rows) == 2              # the first run's line, then one line for this run

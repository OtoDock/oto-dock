"""How a task and a run are answered: the run counts, the model a task resolves to, the
task's view, and a run's targets, delegator and session cost."""

import asyncio
import contextlib

import psycopg

import config
from api.tasks import continuations
from api.tasks.task_machine import _machine_view
from auth import automations
from auth.providers import UserContext
from core.config import spender
from core.permission_modes import DONT_ASK_MODE
from services.scheduler import schedule_text, scheduler, task_kinds
from storage import database as task_store
from storage.agents import agent_store


def _run_count_for(t, history_count: int) -> int:
    """How many times a task ran, as the task views report it. A recurring
    continuation keeps the row counter ``dynamic_tasks.run_count`` — its
    ``max_runs`` bound, which also counts dead-chat skips; every other kind
    reads the run history, because the row counter is never incremented for
    them (it read 0 on a task with hundreds of morning runs, 2026-09-17)."""
    if getattr(t, "task_type", "") == task_kinds.CONTINUATION:
        return max(int(getattr(t, "run_count", 0) or 0), history_count)
    return history_count


def _make_model_resolver():
    """What a task will ACTUALLY run on: its own pins, else for a user-scope
    task its creator's own engine on the agent (the runner's rule,
    ``engine_resolution``; the creator's holdings read once per creator),
    else the agent's default resolved WITH the effective layer (an agent
    default the pinned engine does not serve is skipped for that engine's
    own first choice). Memoized per (agent, layer): the admin listing spans
    agents and every resolution hits the DB. An install with no enabled
    model for the layer resolves to "" = unresolved, which the UI renders
    as nothing rather than a wrong claim."""
    from services.engines import engine_resolution, subscription_pool
    from storage.agents.agent_store import _get_execution_paths
    from storage.billing import subscription_store

    agent_rows: dict[str, dict] = {}
    defaults: dict[tuple[str, str], str] = {}
    layer_rows: dict[str, list[dict]] = {}
    holdings: dict[str, engine_resolution.Holdings] = {}
    catalog: list[engine_resolution.EngineCatalog] = []
    pooled: dict[str, bool] = {}
    notices: dict[tuple, str] = {}
    payers: dict[tuple, spender.Spender] = {}

    def _agent(slug: str) -> dict:
        if slug not in agent_rows:
            agent_rows[slug] = agent_store.get_agent(slug) or {}
        return agent_rows[slug]

    def _payer(t) -> spender.Spender:
        """Who the task's runs spend (``core/config/spender.py``), read
        once per kind of row."""
        key = (t.agent, getattr(t, "created_by", None), getattr(t, "scope", ""),
               getattr(t, "task_type", ""), getattr(t, "spender_sub", None),
               bool(getattr(t, "target_chat_id", None)))
        if key not in payers:
            try:
                payers[key] = spender.run_spender(t)
            except psycopg.Error:
                payers[key] = spender.POOL
        return payers[key]

    def _engine_notice(t, path: str) -> str:
        """The refusal's own sentence for a task whose payer cannot run on
        ``path`` (``spender.refusal``), '' otherwise: a task the shared
        subscriptions pay runs on the pool."""
        payer = _payer(t)
        if not path or not (payer.sub or payer.refused):
            return ""
        key = (payer, path)
        if key not in notices:
            try:
                notices[key] = spender.refusal(payer, path, agent=t.agent,
                                               lane=spender.run_kind(t) is spender.Kind.CHAT_LANE)
            except psycopg.Error:
                notices[key] = ""
        return notices[key]

    def _person_engine(t) -> tuple[str, str]:
        """The payer's engine and model on the task's agent for an unpinned
        task a person pays; ("", "") when nothing resolves (a task the
        shared subscriptions pay takes the agent's default)."""
        creator = _payer(t).sub or ""
        if not creator:
            return "", ""
        try:
            if creator not in holdings:
                holdings[creator] = engine_resolution.person_holdings(creator)
            if not catalog:
                catalog.append(engine_resolution.engine_catalog())
            r = engine_resolution.resolve_for_person(_agent(t.agent), holdings[creator], catalog[0])
        except (psycopg.Error, RuntimeError):
            return "", ""
        return r.execution_path, r.model

    def _pool_has(layer: str) -> bool:
        if layer not in pooled:
            try:
                pooled[layer] = subscription_pool.layer_platform_configured(layer)
            except psycopg.Error:
                pooled[layer] = True
        return pooled[layer]

    def _models(layer: str) -> list[dict]:
        if layer not in layer_rows:
            try:
                layer_rows[layer] = subscription_store.list_models(layer)
            except psycopg.Error:
                layer_rows[layer] = []
        return layer_rows[layer]

    chats: dict[str, dict] = {}

    def resolve(t) -> dict:
        if task_kinds.of(t).fires == task_kinds.WAKE:
            view = continuations.listed_model(t, chats, _agent(t.agent).get("execution_path") or "")
            return {**view, "engine_notice": _engine_notice(t, view["effective_execution_path"])}
        # getattr, not attribute access: the listing also renders duck-typed
        # task defs (the scoping tests' minimal stubs), and task_config_builder
        # reads the same fields the same way.
        # The pin as the run will use it: a retired id as its successor.
        override_model = config.live_model_id(getattr(t, "override_model", None) or "")
        override_path = getattr(t, "override_execution_path", None) or ""
        # An engine pin as given; a model pin without one runs where the
        # model is offered, the creator's own engine first (the runner's
        # rule); an unpinned task follows its creator's engine.
        person_path, person_model = ("", "") if override_path else _person_engine(t)
        path = override_path or person_path or (_agent(t.agent).get("execution_path") or "")
        if override_model and not override_path:
            with contextlib.suppress(psycopg.Error):
                path = engine_resolution.engine_for_model(_agent(t.agent), override_model, first=path) or path
        key = (t.agent, path)
        if key not in defaults:
            try:
                defaults[key] = config.resolve_agent_model(t.agent, layer=path or None)
            except (RuntimeError, psycopg.Error):
                defaults[key] = ""
        model = override_model or (person_model if person_path else "") or defaults[key]
        if override_model:
            source = "pinned"
        elif override_path:
            source = "layer default"
        elif person_path:
            source = "your engine"
        else:
            source = "agent default"
        tier, tier_label, _good_at = config.get_model_tier(model) if model else (None, "", "")
        warnings: list[str] = []
        if override_path and override_path not in _get_execution_paths(_agent(t.agent)):
            warnings.append(f"the pinned engine '{override_path}' is not enabled for this agent")
        if override_path and not _payer(t).sub and not _pool_has(override_path):
            warnings.append(f"the platform has no '{override_path}' subscription for the "
                            "agent's own runs")
        if override_model:
            rows = [m for m in _models(path) if m.get("model_id") == override_model]
            if not rows:
                warnings.append(f"the pinned model '{override_model}' is not offered on '{path}'")
            elif not any(m.get("enabled") for m in rows):
                warnings.append(f"the pinned model '{override_model}' is disabled")
        return {
            "effective_model": model,
            "effective_execution_path": path,
            "effective_model_source": source,
            "effective_model_tier": tier,
            "tier_label": tier_label,
            "pin_warnings": warnings,
            "engine_notice": _engine_notice(t, path),
        }

    return resolve


def _task_view(t, u: UserContext, resolve, job: dict | None,
               platform_tz: str | None = None, *, moved_from: dict | None = None,
               reach: frozenset[str] = frozenset()) -> dict:
    """One task row as both schedules pages and the schedules MCP read it:
    the definition, what it runs on, the zone it fires in, its schedule in
    words, who it was transferred from, and the caller's permission flags.
    ``moved_from`` is ``offboarding_transfer.transferred_from_names`` for the
    rows being shown, ``reach`` the caller's ``task_access.session_reach``."""
    d = t.model_dump()
    d["permission_mode"] = d.get("permission_mode") or DONT_ASK_MODE
    d["transferred_from_name"] = (moved_from or {}).get(d.get("transferred_from") or "", "")
    d["next_run_time"] = job["next_run_time"] if job else None
    # The truth beside ``enabled``: a row that can no longer fire by itself
    # (a one-shot whose time passed with no job left), and a recurring
    # wake's skips in a row while its chat had not taken the previous one.
    d["will_not_fire"] = scheduler.will_not_fire(t, job is not None)
    d["wake_skips"] = scheduler.wake_skips(t.id)
    # The zone the cron and a naive run_at are read in: the row's own, else
    # the platform's — no non-admin endpoint carries the platform zone, and
    # a tab showing "Daily at 08:00" beside a browser-zone "Next" needs it.
    # getattr: the listing also renders duck-typed rows (the scoping tests).
    d["effective_tz"] = getattr(t, "user_tz", None) or platform_tz or config.get_platform_timezone()
    d["schedule_text"] = schedule_text.describe(d)
    if getattr(t, "task_type", "") == task_kinds.APP:
        # An app handler row runs no LLM turn: no model claim on it.
        d.update({"effective_model": "", "effective_execution_path": "",
                  "effective_model_source": "", "effective_model_tier": None,
                  "tier_label": "", "pin_warnings": [], "engine_notice": ""})
    else:
        d.update(resolve(t))
        # The notice speaks to the person whose engine is missing.
        if t.created_by != u.sub:
            d["engine_notice"] = ""
    d.update(_machine_view(getattr(t, "target_machine", "") or ""))

    # What the caller may do with the row: the rule the routes ask.
    row = automations.row_of(automations.TASK, {
        "agent": t.agent, "scope": t.scope, "created_by": t.created_by})

    def _may(act: str) -> bool:
        return automations.may(u, automations.TASK, row, act, reach=reach)
    d["can_run"] = _may(automations.USE)
    d["can_delete"] = _may(automations.STOP)
    d["can_pause"] = d["can_delete"] and t.enabled
    d["can_resume"] = _may(automations.RESUME) and not t.enabled
    return d


def _label_run_targets(runs: list[dict]) -> list[dict]:
    """Each run's ``execution_target_label``: where it ran, as a person reads
    it (each place read once); and a check's run the title of the chat it
    judged (``judged_chat_title``, the chats read in one query).
    Synchronous: the DB executor."""
    from services.remote import chat_targets
    from storage.chat import db_chats
    labels: dict[str, str] = {}
    for r in runs:
        where = r.get("execution_target") or ""
        if where not in labels:
            labels[where] = chat_targets.label_of(where)
        r["execution_target_label"] = labels[where]
    judged = sorted({r["judged_chat_id"] for r in runs if r.get("judged_chat_id")})
    if judged:
        chats = db_chats.get_chats_by_ids(judged)
        for r in runs:
            chat = chats.get(r.get("judged_chat_id") or "")
            if chat is not None:
                r["judged_chat_title"] = chat.get("title") or ""
    return runs


async def _enrich_run_with_delegator(run: dict) -> dict:
    """Add delegating agent info to run dict if this is a delegate task."""
    dyn = await asyncio.to_thread(task_store.get_dynamic_task, run["task_id"])
    if dyn and dyn.get("on_complete_agent"):
        slug = dyn["on_complete_agent"]
        agent_data = await asyncio.to_thread(agent_store.get_agent, slug)
        run["delegating_agent"] = slug
        run["delegating_agent_display_name"] = agent_data["display_name"] if agent_data else slug
        run["delegating_agent_color"] = agent_data.get("color", "") if agent_data else ""
    return run


async def _enrich_run_with_session_cost(run: dict) -> dict:
    """Add session-level cost totals for multi-turn tasks."""
    sid = run.get("session_id")
    if sid:
        total_cost, turn_count = await asyncio.to_thread(task_store.get_session_cost, sid)
        if turn_count > 1:
            run["session_cost_usd"] = total_cost
            run["session_turn_count"] = turn_count
    return run

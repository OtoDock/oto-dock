"""The template's tasks, triggers and notifications seeded for the agent and for each
person: the engine pins checked, each row written once, a trigger paired with its task."""

from __future__ import annotations

import contextlib
import dataclasses
import logging

from fastapi import HTTPException

import config
from auth import roles
from services.community.community_agent_template_store import (
    CommunityAgentTemplate,
    TaskItem,
)
from services.scheduler import task_fields, task_kinds

logger = logging.getLogger("otodock.community-agent-installer")


# ---------------------------------------------------------------------------
# Template-item seeding
# ---------------------------------------------------------------------------

def _engine_name(path: str) -> str:
    """An engine as a person reads it (its layer's display name), or ''
    when this platform has no such engine."""
    from core.session.session_manager import get_layer_capabilities
    caps = get_layer_capabilities(path) if path else None
    return caps.display_name if caps else ""


def task_pin_problem(agent_slug: str, model: str | None, layer: str | None) -> str | None:
    """Why a template task's ``override_model`` / ``layer`` is outside what
    ``agent_slug`` has enabled (``spawn_authz.validate_spawn_overrides``,
    the rule the schedules API holds a pinned task to), as a sentence for
    the person installing it, or None. A retired model is judged as its
    successor, the model the run would use."""
    model = config.live_model_id(model or "") or None
    if not (model or layer):
        return None
    from services.delegation.spawn_authz import validate_spawn_overrides
    try:
        validate_spawn_overrides(agent_slug, layer or None, None)
    except HTTPException:
        named = _engine_name(layer or "")
        return (f"{named} is not turned on for this agent." if named
                else "The engine it asks for is not turned on for this agent.")
    try:
        validate_spawn_overrides(agent_slug, layer or None, model)
    except HTTPException:
        engine = _engine_name(layer or "")
        return (f"The model {model} is not turned on for {engine}." if engine
                else f"The model {model} is not turned on for any engine this agent allows.")
    return None


def resolve_task_pins(
    agent_slug: str, template: CommunityAgentTemplate,
) -> tuple[CommunityAgentTemplate, list[str]]:
    """``template`` with each task's pins as ``agent_slug`` can run them: a
    retired model as its successor; a pair the agent cannot run dropped
    together (the task runs on the agent's default), named in the notes.
    The installer and the updater call it before the record is written,
    so the record holds the answer and every seed of the item agrees."""
    notes: list[str] = []
    tasks: list[TaskItem] = []
    for item in template.tasks:
        if item.override_model or item.layer:
            problem = task_pin_problem(agent_slug, item.override_model, item.layer)
            if problem:
                notes.append(f"The task '{item.slug}' runs with no model choice, on its person's own engine "
                             f"or the agent's default engine. {problem}")
                item = dataclasses.replace(item, override_model=None, layer=None)
            else:
                item = dataclasses.replace(
                    item, override_model=config.live_model_id(item.override_model or "") or None)
        if task_fields.mode_problem(agent_slug, item.layer, item.permission_mode):
            notes.append(f"The task '{item.slug}' runs on Don't Ask. The engine it runs on has no reviewer.")
            item = dataclasses.replace(item, permission_mode="")
        tasks.append(item)
    if not notes and tasks == template.tasks:
        return template, notes
    return dataclasses.replace(template, tasks=tasks), notes


def _seed_pins(item: TaskItem, agent_slug: str) -> tuple[str, str]:
    """The row's ``override_model`` and ``override_execution_path``: the
    item's (resolved at install) while the agent still runs them; a pin the
    agent lost since is left out for this row, never one added."""
    if not (item.override_model or item.layer):
        return "", ""
    problem = task_pin_problem(agent_slug, item.override_model, item.layer)
    if problem:
        logger.info("template task %s on %s seeded on the agent's default: %s",
                    item.slug, agent_slug, problem)
        return "", ""
    return config.live_model_id(item.override_model or ""), item.layer or ""


def _seed_mode(item: TaskItem, agent_slug: str) -> str:
    """The row's ``permission_mode``: the item's while the agent still runs
    it; a mode the engine lost since is seeded as Don't Ask."""
    if task_fields.mode_problem(agent_slug, item.layer, item.permission_mode):
        logger.info("template task %s on %s seeded on Don't Ask: its engine has no Auto",
                    item.slug, agent_slug)
        return ""
    return item.permission_mode


def _seed_tasks(
    agent_slug: str, template: CommunityAgentTemplate, installer_user_sub: str | None,
) -> int:
    """Seed agent-scope tasks + the installer's user-scope tasks at install time.

    Later joiners pick up their user-scope items via
    :func:`on_user_added_to_agent` reading the persisted
    ``agents.community_template_data`` column.
    """
    count = 0
    for item in template.tasks:
        if item.scope != "agent":
            continue
        created_by = installer_user_sub or ""
        if _create_task_idempotent(item, agent_slug, created_by, template.slug):
            count += 1
    if installer_user_sub:
        # Installer is auto-assigned the manager role for their new agent
        # (see _assign_installer_as_manager), so the role filter runs
        # against "manager" here.
        count += _seed_tasks_for_user(
            agent_slug, template, installer_user_sub, "manager",
        )
    return count


def _seed_tasks_for_user(
    agent_slug: str,
    template: CommunityAgentTemplate,
    user_sub: str,
    role: str,
) -> int:
    """Seed every user-scope template task that targets ``role`` for ``user_sub``.

    Idempotent via ``idx_dyn_tasks_tpl_user`` — re-runs of the same (agent,
    template_item_slug, user_sub) tuple no-op. Skips items where
    ``auto_create_for_new_users`` is false or where ``roles`` restricts to
    a different per-agent role.
    """
    count = 0
    for item in template.tasks:
        if item.scope != "user":
            continue
        if not item.auto_create_for_new_users:
            continue
        if item.roles and role not in item.roles:
            continue
        if _create_task_idempotent(item, agent_slug, user_sub, template.slug):
            count += 1
    return count


def _create_task_idempotent(
    item, agent_slug: str, created_by: str, template_slug: str,
) -> bool:
    """Returns True if a new row was created, False if it already existed
    (idempotent guard catches the unique-index violation)."""
    import psycopg

    from core.session.session_state import get_user_tz
    from storage import database as db

    task_id = f"task-{template_slug}-{item.slug}-{agent_slug}-{created_by or 'agent'}"[:120]
    enabled = _seeded_enabled(item)
    # The template author wrote the cron for the company clock: an
    # agent-scope task stays NULL so it follows the platform timezone (a
    # literal never follows a later change of that setting); a user-scope
    # task takes the installer's own zone when their dashboard reported one.
    user_tz = get_user_tz(created_by) if item.scope == "user" and created_by else None
    schedule = item.cron if item.schedule_kind == "cron" else None
    interval = item.interval_seconds if item.schedule_kind == "interval" else None
    run_at = item.run_at if item.schedule_kind == "run_at" else None
    # Platform task_type vocabulary is scheduled/one_time/trigger (see
    # scheduler.TaskDefinition) — cron and interval are both "scheduled";
    # the schedule/interval columns carry the how.
    task_type = (
        "scheduled" if item.schedule_kind in ("cron", "interval") else "one_time"
    )
    try:
        override_model, override_layer = _seed_pins(item, agent_slug)
        db.create_dynamic_task(
            task_id=task_id, agent=agent_slug, name=item.description or item.slug,
            prompt=item.prompt, llm_mode="cli", task_type=task_type,
            schedule=schedule, run_at=run_at,
            delay_seconds=None, interval_seconds=interval,
            timeout_seconds=item.timeout_seconds or task_fields.DEFAULT_TIMEOUT_S,
            created_by=created_by, scope=item.scope,
            on_complete_agent=None, on_complete_prompt=None,
            on_complete_session_id=None, on_complete_chat_id=None,
            continue_session=None, use_persistent=False,
            notification_mode=item.notification_mode, notify_severity="info",
            user_tz=user_tz,
            community_template=template_slug,
            community_template_item_slug=item.slug,
            override_model=override_model, override_execution_path=override_layer,
            notify_audience=item.audience or roles.EDITOR,
            permission_mode=_seed_mode(item, agent_slug),
        )
        # Set enabled flag if needed (default in CREATE TABLE is TRUE; pause
        # via an UPDATE when default_state='paused').
        if not enabled:
            from storage.pg import get_conn
            with get_conn() as conn:
                conn.execute(
                    "UPDATE dynamic_tasks SET enabled = FALSE WHERE id = %s",
                    (task_id,),
                )
                conn.commit()
        schedule_task_row(task_id)
        return True
    except psycopg.errors.UniqueViolation:
        return False
    except Exception:
        logger.exception("Failed to seed task %s for agent %s", item.slug, agent_slug)
        return False


def schedule_task_row(task_id: str) -> None:
    """A seeded or rewritten task row reaches the running scheduler now —
    the store write alone registers it only at the next start (and a job
    keeps the task as it was registered: its prompt, its timing). Any
    thread: the asyncio scheduler takes a job from a worker thread. A
    paused row is left unregistered, as ``resume`` expects."""
    if config.SCHEDULER_MODE == "standalone":
        return
    try:
        from services.scheduler import scheduler
        from storage.automation import db_tasks
        if not scheduler.get_scheduler().running:
            return
        with contextlib.suppress(Exception):          # no job yet
            scheduler.get_scheduler().remove_job(f"task_{task_id}")
        row = db_tasks.get_dynamic_task(task_id)
        if row and row.get("enabled"):
            scheduler._register_task(scheduler._row_to_task(row))
    except Exception:
        logger.exception("task %s: not registered with the scheduler (the next start does it)",
                         task_id)


def schedule_notification_row(notification_id: str) -> None:
    """The same for a seeded or rewritten scheduled notification."""
    if config.SCHEDULER_MODE == "standalone":
        return
    try:
        from services.notifications import notification_manager
        from storage.automation import notification_store
        notification_manager.unregister_notification(notification_id)
        row = notification_store.get_notification(notification_id)
        if row and row.get("enabled"):
            notification_manager._register_notification(row)
    except Exception:
        logger.exception("notification %s: not registered with the scheduler (the next start "
                         "does it)", notification_id)


def _seed_triggers(
    agent_slug: str, template: CommunityAgentTemplate, installer_user_sub: str | None,
) -> int:
    """Seed agent-scope triggers + the installer's user-scope triggers at install time.

    Template ``trigger.prompt`` is realized as a paired
    ``dynamic_tasks`` row with ``task_type='trigger'`` plus a trigger row
    linked via ``task_id``. The legacy ``prompt_template`` column was
    dropped along with the inline-prompt fire path.

    Later joiners pick up their user-scope triggers via
    :func:`on_user_added_to_agent`.
    """
    count = 0
    for item in template.triggers:
        if item.scope != "agent":
            continue
        created_by = installer_user_sub or ""
        if _seed_trigger_with_paired_task(item, agent_slug, created_by, template.slug):
            count += 1
    if installer_user_sub:
        count += _seed_triggers_for_user(
            agent_slug, template, installer_user_sub, "manager",
        )
    return count


def _seed_triggers_for_user(
    agent_slug: str,
    template: CommunityAgentTemplate,
    user_sub: str,
    role: str,
) -> int:
    """Seed every user-scope template trigger targeting ``role`` for ``user_sub``."""
    count = 0
    for item in template.triggers:
        if item.scope != "user":
            continue
        if not item.auto_create_for_new_users:
            continue
        if item.roles and role not in item.roles:
            continue
        if _seed_trigger_with_paired_task(
            item, agent_slug, user_sub, template.slug,
        ):
            count += 1
    return count


def _seed_trigger_with_paired_task(
    item, agent_slug: str, created_by: str, template_slug: str,
) -> bool:
    """Create a ``dynamic_tasks(task_type='trigger')`` + ``triggers`` pair.

    Returns True iff at least the trigger row was inserted (the task is
    created idempotently as well). Both rows carry matching
    ``community_template`` + ``community_template_item_slug`` so the
    template's cleanup hook can wipe them together.
    """
    import psycopg

    from core.session.session_state import get_user_tz
    from storage import database as db
    from storage.automation import trigger_store

    # A row is found by its item, whatever version seeded it and whatever id
    # it was given then; a new one's ids name the agent, so a second agent
    # from the same template gets its own, and its task's id never meets a
    # scheduled task's.
    owner = created_by if item.scope == "user" else None
    if trigger_store.find_template_trigger(agent_slug, item.slug, owner) is not None:
        return False
    suffix = created_by or "agent"
    held = db.find_template_task(agent_slug, f"{item.slug}__task", owner)
    task_id = held["id"] if held else f"task-trig-{template_slug}-{item.slug}-{agent_slug}-{suffix}"[:120]
    trig_id = f"trig-{template_slug}-{item.slug}-{agent_slug}-{suffix}"[:120]
    enabled = _seeded_enabled(item)
    # Same zone rule as _create_task_idempotent (display only here: the
    # scheduler never registers a trigger-type task).
    user_tz = get_user_tz(owner) if owner else None

    # Ensure the paired trigger task exists. An existing task (UniqueViolation)
    # is fine — same idempotency contract as task seeder.
    try:
        with contextlib.suppress(psycopg.errors.UniqueViolation):
            if not held:
                db.create_dynamic_task(
                    task_id=task_id, agent=agent_slug,
                    name=f"[trigger] {item.description or item.slug}",
                    prompt=item.prompt, llm_mode="cli", task_type=task_kinds.TRIGGER,
                    schedule=None, run_at=None,
                    delay_seconds=None, interval_seconds=None,
                    timeout_seconds=600, created_by=created_by, scope=item.scope,
                    on_complete_agent=None, on_complete_prompt=None,
                    on_complete_session_id=None, on_complete_chat_id=None,
                    continue_session=None, use_persistent=False,
                    notification_mode="manual", notify_severity="info",
                    user_tz=user_tz,
                    community_template=template_slug,
                    community_template_item_slug=f"{item.slug}__task",
                    notify_audience=item.audience or roles.EDITOR,
                )
    except Exception:
        logger.exception("Failed to seed trigger-task %s for agent %s",
                         item.slug, agent_slug)
        return False

    # Create the trigger row linked to the task.
    try:
        trigger_store.create_trigger(
            trigger_id=trig_id,
            slug=item.slug, name=item.description or item.slug,
            scope=item.scope, agent=agent_slug, created_by=created_by,
            task_id=task_id,
            enabled=enabled,
            community_template=template_slug,
            community_template_item_slug=item.slug,
            notify_audience=item.audience or roles.EDITOR,
        )
        return True
    except psycopg.errors.UniqueViolation:
        # A person's trigger of that name on another agent: their own stays,
        # this one is not added, and they are told; the task made for it goes.
        if not held:
            db.delete_dynamic_task(task_id)
        logger.warning("Trigger %s of agent %s not seeded for %s: the name is taken", item.slug, agent_slug,
                       created_by)
        if owner:
            from services.notifications import notification_manager
            notification_manager.fire_from_thread(
                title=f"{item.description or item.slug}: a trigger was not added",
                body=(f"{agent_slug} comes with a trigger named '{item.slug}'. You already have a trigger "
                      "with that name, so this one was not added."),
                severity="warning", scope="user", target=created_by, source="community_agent",
                source_id=agent_slug)
        return False
    except Exception:
        logger.exception("Failed to seed trigger %s for agent %s",
                         item.slug, agent_slug)
        return False


def _seed_notifications(
    agent_slug: str, template: CommunityAgentTemplate, installer_user_sub: str | None,
) -> int:
    """Seed agent-scope notifications + the installer's user-scope notifications.

    Later joiners pick up their user-scope notifications via
    :func:`on_user_added_to_agent`.
    """
    import psycopg

    from storage.automation import notification_store

    count = 0
    for item in template.notifications:
        if item.scope != "agent":
            continue
        notif_id = f"notif-{template.slug}-{item.slug}-{agent_slug}"
        # An upsert: an existing row (a person's pause, a second seed) is kept.
        if notification_store.get_notification(notif_id) is not None:
            continue
        schedule = item.cron if item.schedule_kind == "cron" else None
        interval = item.interval_seconds if item.schedule_kind == "interval" else None
        run_at = item.run_at if item.schedule_kind == "run_at" else None
        notif_type = "recurring" if item.schedule_kind in ("cron", "interval") else "one_time"
        try:
            notification_store.create_notification(
                notification_id=notif_id, title=item.title, body=item.body,
                severity="info", scope=item.scope, target=None,
                source="template", source_id=f"{template.slug}/{item.slug}",
                notification_type=notif_type,
                schedule=schedule, run_at=run_at, interval_seconds=interval,
                created_by=installer_user_sub, agent_slug=agent_slug,
                community_template=template.slug,
                community_template_item_slug=item.slug,
            )
            _keep_paused(notif_id, item)
            schedule_notification_row(notif_id)
            count += 1
        except psycopg.errors.UniqueViolation:
            continue
        except Exception:
            logger.exception("Failed to seed notification %s", item.slug)
    if installer_user_sub:
        count += _seed_notifs_for_user(
            agent_slug, template, installer_user_sub, "manager",
        )
    return count


def _seed_notifs_for_user(
    agent_slug: str,
    template: CommunityAgentTemplate,
    user_sub: str,
    role: str,
) -> int:
    """Seed every user-scope template notification targeting ``role`` for ``user_sub``.

    ``notification_store.create_notification`` is an UPSERT (``ON CONFLICT (id)
    DO UPDATE``) — admin-edit paths rely on that behavior. The seeder needs a
    different "is this new?" signal, so we ``get_notification`` first and
    skip if the row already exists. (Tasks + triggers raise on PK conflict,
    so they don't need the pre-check.)
    """
    from storage.automation import notification_store

    count = 0
    for item in template.notifications:
        if item.scope != "user":
            continue
        if not item.auto_create_for_new_users:
            continue
        if item.roles and role not in item.roles:
            continue
        notif_id = f"notif-{template.slug}-{item.slug}-{agent_slug}-{user_sub}"
        if notification_store.get_notification(notif_id) is not None:
            continue
        schedule = item.cron if item.schedule_kind == "cron" else None
        interval = item.interval_seconds if item.schedule_kind == "interval" else None
        run_at = item.run_at if item.schedule_kind == "run_at" else None
        notif_type = "recurring" if item.schedule_kind in ("cron", "interval") else "one_time"
        try:
            notification_store.create_notification(
                notification_id=notif_id, title=item.title, body=item.body,
                severity="info", scope=item.scope, target=user_sub,
                source="template", source_id=f"{template.slug}/{item.slug}",
                notification_type=notif_type,
                schedule=schedule, run_at=run_at, interval_seconds=interval,
                created_by=user_sub, agent_slug=agent_slug,
                community_template=template.slug,
                community_template_item_slug=item.slug,
            )
            _keep_paused(notif_id, item)
            schedule_notification_row(notif_id)
            count += 1
        except Exception:
            logger.exception("Failed to seed user-scope notification %s", item.slug)
    return count


def _keep_paused(notif_id: str, item) -> None:
    """A notification the template ships paused is seeded paused (the store
    writes every new row enabled): the scheduler then leaves it alone."""
    from storage.automation import notification_store
    if not _seeded_enabled(item):
        notification_store.set_notification_enabled(notif_id, False)


def _seeded_enabled(item) -> bool:
    """Whether a template item is seeded running: it says ``active``."""
    return item.default_state == "active"

"""Template updates for installed community agents.

An installed agent remembers the template version it came from and the
as-installed hashes of every piece (``community_template_data.baseline``).
When the catalog carries a newer version, a manager plans and applies the
update here: a piece still equal to what the template installed is
REPLACED with the new version, a piece someone changed since is KEPT and
the new version is stored beside it under ``config/community/<version>/``
for the manager to take; new pieces are ADDED; nothing is ever removed.
The version moves last, so a failure mid-way leaves what was applied and a
retry resumes against the pieces' own hashes.

One update runs per agent at a time (an in-process lock; the proxy is one
process) and the apply runs as a background job: the route answers 202,
the presser is told by notification when the report is in.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable, Container
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
from fastapi import HTTPException

import config
from auth import roles
from core import agent_folder, background, layout
from services.community import community_checks, community_persona, template_sig
from services.community.catalog_apps import (
    _installed_runs_server as _installed_runs_server,
    _pause_stale_triggers as _pause_stale_triggers,
    _plan_copy_triggers as _plan_copy_triggers,
    _tree_unchanged as _tree_unchanged,
)
from services.community.community_agent_template_store import (
    CommunityAgentTemplate,
    TemplateValidationError,
    app_item_to_dict,
    load_template_from_dict,
    substitute_template_vars,
    template_to_persistable_dict,
)
from services.infra import safe_fs
from services.infra.path_confinement import PathOutsideRoot, normalize_rel_path
from services.scheduler import task_fields
from storage.agents import agent_store, db_personas
from storage.pg import run_db

logger = logging.getLogger("otodock.community-agent-updater")

_agent_locks: dict[str, asyncio.Lock] = {}
_jobs: dict[str, dict] = {}
# A time.monotonic() stamp, which counts from boot: 0 would hold the first
# sweep back until the host has been up a day.
_last_notify_sweep = float("-inf")
NOTIFY_SWEEP_S = 24 * 3600
BESIDE_DIR = "community"   # config/community/<version>/… holds the kept pieces' new versions
# The version names a folder under config/community: a release number (it
# starts with a digit, so it never names user-apps/ or dashboards/ there).
_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.+_-]{0,63}$")
REMOVED = "removed locally"   # the kept reason of a piece the manager deleted after the install
#: The kept reasons that mean a person changed the piece; the others (no
#: record of the installed version, not a plain file, an app name in use, a
#: refusal) are not updated for a reason of their own.
CHANGED_REASONS = frozenset({"edited locally", "edited, its card offers a merge",
                             "it stopped following the catalog"})
SKILL_NOT_MOVED = "The skill {label} was not updated. An admin can update it on the MCP Servers page."


# ── detection ───────────────────────────────────────────────────────────────


def catalog_is_newer(catalog_version: str | None, installed: str | None) -> bool:
    from services.community.community_catalog import _catalog_is_newer
    return _catalog_is_newer(catalog_version, installed)


def detect(agent_row: dict | None, entry: dict | None) -> dict:
    """``{installed_version, catalog_version, update_available, compat_ok}``
    for one installed agent against its catalog entry. A locally authored
    agent (``local:`` provenance) never updates."""
    from services.community import community_catalog
    installed = str((agent_row or {}).get("community_template_version") or "")
    catalog = str((entry or {}).get("version") or "") if entry else ""
    provenance = str((agent_row or {}).get("community_template") or "")
    compat = bool(entry) and community_catalog.platform_version_ok(cast("dict", entry).get("platform_min_version"))
    return {
        "installed_version": installed,
        "catalog_version": catalog,
        "update_available": bool(entry) and not provenance.startswith("local:")
        and catalog_is_newer(catalog, installed),
        "compat_ok": compat,
    }


async def installed_versions() -> dict[str, dict]:
    """``{agent_slug: {template, version}}`` for every template install."""
    from storage.pg import get_conn

    def _q():
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT slug, community_template, community_template_version FROM agents "
                "WHERE community_template IS NOT NULL").fetchall()
        return {r["slug"]: {"template": r["community_template"],
                            "version": r["community_template_version"] or ""} for r in rows}
    return await asyncio.to_thread(_q)


def status(agent_slug: str) -> dict:
    """The running or last update job of an agent."""
    job = _jobs.get(agent_slug)
    if not job:
        return {"running": False}
    return {"running": job["status"] in ("starting", "running"), **{k: v for k, v in job.items() if k != "task"}}


# ── the catalog side ────────────────────────────────────────────────────────


async def _fetch_new(agent_row: dict) -> tuple[CommunityAgentTemplate, Path, dict]:
    """The catalog's current version of the agent's template, loaded, the
    folder the caller removes and its registry entry. Refuses a local
    template, a catalog version that is not newer, and a version this
    platform cannot run."""
    from services.community import community_agents_catalog, community_catalog
    provenance = str(agent_row.get("community_template") or "")
    if not provenance:
        raise HTTPException(400, "this agent was not installed from a community template")
    if provenance.startswith("local:"):
        raise HTTPException(400, "a locally authored template has no catalog version to update from")
    try:
        registry = await community_agents_catalog.fetch_registry()
    except Exception as exc:
        logger.warning("update plan of %s: could not load the community agents: %s",
                       agent_row.get("slug"), exc)
        raise HTTPException(502, community_catalog.load_refusal(
            "community agents", community_agents_catalog.REGISTRY_RAW_URL, exc)) from exc
    entry = next((e for e in registry.get("agents", []) if e.get("slug") == provenance), None)
    if not entry:
        raise HTTPException(404, f"the template '{provenance}' is no longer in the catalog")
    found = detect(agent_row, entry)
    if not found["update_available"]:
        raise HTTPException(409, f"already at {found['installed_version'] or 'the catalog version'}")
    community_catalog.require_platform_compat(provenance, entry.get("platform_min_version"))
    folder: Path | None = None
    try:
        template, folder = await community_agents_catalog.fetch_template(provenance)
        if not _VERSION_RE.match(template.version):
            raise TemplateValidationError(f"version {template.version!r} is not a release number")
    except TemplateValidationError as exc:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(400, detail={
            "error": "invalid_template", "message": f"Invalid catalog template: {exc}",
            "problems": exc.problems}) from exc
    return template, folder, entry


# ── the layers ──────────────────────────────────────────────────────────────


class UpdateFailed(RuntimeError):
    """An update that stopped before its version moved: the agent stays on
    its old version, and ``report`` holds what its layers had already
    changed (a retry resumes against the pieces' own hashes)."""

    def __init__(self, cause: BaseException, report: dict) -> None:
        super().__init__(str(cause))
        self.report = report


@dataclasses.dataclass
class _Run:
    agent: str
    agent_dir: Path
    new: CommunityAgentTemplate
    old: CommunityAgentTemplate | None
    old_data: dict
    baseline: dict
    apply: bool
    by_sub: str
    by_role: str
    # The layers run in worker threads; a config write is pushed to the
    # satellites on this loop.
    loop: asyncio.AbstractEventLoop | None = None
    report: dict = dataclasses.field(default_factory=lambda: {
        "replaced": [], "added": [], "kept": [], "unchanged": 0,
        "pending_apps": [], "offered_checks": [], "members": {}, "mcps": {}, "ignored_fields": [],
        "task_pins_dropped": []})
    # The new version's record of each app, as ``_apply_now`` writes it once
    # the layers ran (``catalog_apps``): the seeds of this run are cut from it.
    app_records: dict[str, dict] = dataclasses.field(default_factory=dict)
    # The persona (``community_persona.layer``): the community texts the
    # update's last write adds (version, text, why, expected hash), and for
    # the move of a persona still one part, the hash of the ``agent.md`` it
    # read and the managers' part written after that write.
    persona_rows: list[tuple[str, str, str, str | None]] = dataclasses.field(default_factory=list)
    persona_finish: tuple[str, str] | None = None
    # The weekly update: the same update run by nobody, with rules of its own
    # where a person would have answered (``_layer_apps``,
    # ``community_checks.layer``, ``_layer_mcps``).
    weekly: bool = False

    @property
    def beside(self) -> Path:
        return self.agent_dir / layout.CONFIG / BESIDE_DIR / self.new.version

    def sub(self, text: str) -> str:
        return substitute_template_vars(text, self.agent)

    def replaced(self, what: str) -> None:
        self.report["replaced"].append(what)

    def added(self, what: str) -> None:
        self.report["added"].append(what)

    def same(self) -> None:
        self.report["unchanged"] += 1

    def removed(self, what: str) -> None:
        """A piece the installed version had and the agent no longer has was
        removed on purpose: the update leaves it out and says so (the
        reseed route exists for a recovery)."""
        self.report["kept"].append({"what": what, "reason": REMOVED, "path": "", "new_path": ""})

    def kept(self, what: str, reason: str, path: str, new_rel: str, new_text: str | None = None) -> None:
        """A locally changed piece stays; the new version's text lands beside
        it for "Update this file"."""
        if self.apply and new_text is not None:
            from services.community.template_app_seeder import guard
            _write(guard(self.agent_dir, self.beside / new_rel), new_text)
        self.report["kept"].append({
            "what": what, "reason": reason, "path": path,
            "new_path": f"config/{BESIDE_DIR}/{self.new.version}/{new_rel}",
        })


def _sha(text: str) -> str:
    return template_sig.sha256_text(text)


#: A template piece (a persona, a guide, a context file, a check's script)
#: is read whole, at most this much.
_PIECE_MAX_BYTES = 8 * 1024 * 1024


def _read(path: Path) -> str | None:
    """A piece's text, read beneath the agent's real folder with no link
    followed; None when it is not there, not a plain file or not text."""
    try:
        data = safe_fs.read_bytes_beneath(*agent_folder.beneath_agent(path), max_size=_PIECE_MAX_BYTES)
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _write(path: Path, text: str) -> None:
    """A piece written whole beneath the agent's real folder with no link
    followed: a link at the name is replaced, never written through."""
    safe_fs.atomic_write_beneath(*agent_folder.beneath_agent(path), text.encode("utf-8"),
                                 mkdirs=True, fsync=False)


def _file_layer(run: _Run, what: str, path: Path, rel: str, new_text: str, base_sha: str | None,
                new_rel: str, *, add_when_missing: bool) -> None:
    """The rule every file piece follows: missing → added (or left alone),
    equal to the new → unchanged, equal to the baseline → replaced,
    anything else → kept with the new version beside."""
    from services.community.template_app_seeder import guard
    local = _read(path)
    if local is None and _piece_kind(path) != "missing":
        # There, but not a plain text file within the cap: kept, never taken for missing.
        run.kept(what, "not a plain text file", rel, new_rel, new_text=new_text)
        return
    if local is None:
        if not add_when_missing:
            return
        if run.apply:
            _write(guard(run.agent_dir, path), new_text)
            _push(run, path)
        run.added(what)
        return
    if local == new_text:
        run.same()
        return
    if base_sha and _sha(local) == base_sha:
        if run.apply:
            _write(guard(run.agent_dir, path), new_text)
            _push(run, path)
        run.replaced(what)
        return
    run.kept(what, "edited locally" if base_sha else "no record of the installed version",
             rel, new_rel, new_text=new_text)


def _push(run: _Run, path: Path) -> None:
    """A config write reaches the satellites like any other."""
    from services.infra import file_bookkeeping
    rel = path.relative_to(run.agent_dir).as_posix()
    if run.loop is not None and not run.loop.is_closed():
        asyncio.run_coroutine_threadsafe(
            file_bookkeeping.push_file_write(run.agent, rel, path, writer=None), run.loop)


def _layer_description(run: _Run) -> None:
    """The agent's description column follows the template's while it still
    reads what the installed version said."""
    row = agent_store.get_agent(run.agent) or {}
    local = str(row.get("description") or "")
    new = run.new.description
    if local == new:
        run.same()
        return
    old = run.old.description if run.old and run.old.description else None
    if old is not None and local == old:
        if run.apply:
            agent_store.update_agent(run.agent, description=new)
        run.replaced("the description")
        return
    run.report["kept"].append({"what": "the description",
                               "reason": "edited locally" if old else "no record of the installed version",
                               "path": "", "new_path": ""})


def _strip_context(rel: str) -> str:
    return rel.split("/", 1)[1] if rel.startswith("context/") else rel


def _layer_context(run: _Run) -> None:
    """The record keeps no context text, only the baseline's hashes: a
    file the baseline knows and the disk lacks was removed."""
    base = run.baseline.get("context") or {}
    old_names = {_strip_context(r) for r in base}
    for rel, content in sorted(run.new.context_files.items()):
        stripped = _strip_context(rel)
        path = run.agent_dir / layout.CONFIG / layout.CONTEXT / stripped
        if stripped in old_names and _piece_kind(path) == "missing":
            run.removed(f"context/{stripped}")
            continue
        _file_layer(run, f"context/{stripped}", path,
                    f"config/context/{stripped}", run.sub(content), base.get(rel),
                    f"context/{stripped}", add_when_missing=True)


def _layer_setup(run: _Run) -> None:
    """The agent-wide guide is rewritten only while the old one is still
    there: a completed setup is never resurrected."""
    if run.new.setup_md is None:
        return
    path = run.agent_dir / layout.CONFIG / layout.CONTEXT / "setup.md"
    if _piece_kind(path) == "missing":
        run.report.setdefault("notes", []).append("the setup guide was completed; the new one was not added")
        return
    _file_layer(run, "the setup guide (setup.md)", path, "config/context/setup.md",
                run.sub(run.new.setup_md), run.baseline.get("setup"), "setup.md", add_when_missing=False)


def _layer_user_setup(run: _Run) -> None:
    """The canonical per-user guide follows the file rule; a member's own
    copy is replaced while it is still the installed version's text, or
    the old canonical text when the canonical itself moves to the new
    version — a guide a manager edited (kept) stays in every copy made
    from it, and a member mid-onboarding on an edited copy keeps theirs."""
    if run.new.user_setup_md is None:
        return
    canonical = run.agent_dir / layout.CONFIG / "user-setup.md"
    old_text = _read(canonical)
    new_text = run.sub(run.new.user_setup_md)
    base = run.baseline.get("user_setup")
    follows = old_text is None or old_text == new_text or bool(base and _sha(old_text) == base)
    _file_layer(run, "the per-user guide (user-setup.md)", canonical, "config/user-setup.md",
                new_text, base, "user-setup.md", add_when_missing=True)
    replaced = kept = 0
    users_dir = run.agent_dir / layout.USERS
    try:
        step = next(safe_fs.walk_beneath(*agent_folder.beneath_agent(users_dir)))
        members = sorted(step.dirs)
    except (OSError, StopIteration):
        members = []
    for name in members:
        copy = users_dir / name / layout.CONTEXT / "user-setup.md"
        text = _read(copy)
        if text is None or text == new_text:
            continue
        if (base and _sha(text) == base) or (follows and text == old_text):
            if run.apply:
                _write(copy, new_text)
                _push(run, copy)
            replaced += 1
        else:
            kept += 1
    run.report["members"]["user_setup_replaced"] = replaced
    run.report["members"]["user_setup_kept"] = kept


def _members(agent: str) -> list[dict]:
    from storage.identity import db_users
    return db_users.get_agent_users(agent)


def _layer_items(run: _Run) -> None:
    """Tasks, triggers and notifications: a new item is seeded for the agent
    and for every member its role admits; an existing row whose template
    fields still equal the installed version's takes the new ones; an
    edited row is kept."""
    from services.community import community_agent_installer as inst
    from storage.automation import db_tasks, notification_store
    old_tasks = {t.slug: t for t in (run.old.tasks if run.old else [])}
    old_notifs = {n.slug: n for n in (run.old.notifications if run.old else [])}
    old_trigs = {t.slug: t for t in (run.old.triggers if run.old else [])}
    members = _members(run.agent)
    tslug = run.new.slug

    for item in run.new.tasks:
        what = f"the task '{item.slug}'"
        rows: list[dict] = []
        if item.scope == "agent":
            r = db_tasks.find_template_task(run.agent, item.slug)
            rows = [r] if r else []
        else:
            for m in members:
                r = db_tasks.find_template_task(run.agent, item.slug, m["sub"])
                if r:
                    rows.append(r)
        if not rows:
            if not _reaches_anyone(item, members):
                continue
            if item.slug in old_tasks:
                run.removed(what)
                continue
            if run.apply:
                if item.scope == "agent":
                    inst._create_task_idempotent(item, run.agent, run.by_sub, tslug)
                else:
                    for m in members:
                        inst._seed_tasks_for_user(run.agent, dataclasses.replace(run.new, tasks=[item]),
                                                  m["sub"], m["agent_role"])
            run.added(what)
            continue
        prev = old_tasks.get(item.slug)
        for r in rows:
            _merge_task_row(run, r, item, prev, what)

    for trig in run.new.triggers:
        what = f"the trigger '{trig.slug}'"
        key = f"{trig.slug}__task"
        rows = []
        if trig.scope == "agent":
            r = db_tasks.find_template_task(run.agent, key)
            rows = [r] if r else []
        else:
            for m in members:
                r = db_tasks.find_template_task(run.agent, key, m["sub"])
                if r:
                    rows.append(r)
        if not rows:
            if not _reaches_anyone(trig, members):
                continue
            if trig.slug in old_trigs:
                run.removed(what)
                continue
            if run.apply:
                if trig.scope == "agent":
                    inst._seed_trigger_with_paired_task(trig, run.agent, run.by_sub, tslug)
                else:
                    for m in members:
                        inst._seed_triggers_for_user(run.agent, dataclasses.replace(run.new, triggers=[trig]),
                                                     m["sub"], m["agent_role"])
            run.added(what)
            continue
        _merge_trigger_rows(run, trig, old_trigs.get(trig.slug), rows, what)

    for notif in run.new.notifications:
        what = f"the notification '{notif.slug}'"
        ids = ([f"notif-{tslug}-{notif.slug}-{run.agent}"] if notif.scope == "agent"
               else [f"notif-{tslug}-{notif.slug}-{run.agent}-{m['sub']}" for m in members])
        rows = [r for r in (notification_store.get_notification(i) for i in ids) if r]
        if not rows:
            if not _reaches_anyone(notif, members):
                continue
            if notif.slug in old_notifs:
                run.removed(what)
                continue
            if run.apply:
                if notif.scope == "agent":
                    inst._seed_notifications(run.agent, dataclasses.replace(run.new, notifications=[notif]), None)
                else:
                    for m in members:
                        inst._seed_notifs_for_user(run.agent, dataclasses.replace(run.new, notifications=[notif]),
                                                   m["sub"], m["agent_role"])
            run.added(what)
            continue
        prev_notif = old_notifs.get(notif.slug)
        want = notif_fields(notif)
        for r in rows:
            def _eq(fields: dict, r: dict = r) -> bool:
                return all(str(r.get(k) or "") == str(v or "") for k, v in fields.items())
            if _eq(want):
                run.same()
            elif prev_notif is not None and _eq(notif_fields(prev_notif)):
                if run.apply:
                    notification_store.update_notification(r["id"], dict(
                        want, notification_type="recurring" if (want["schedule"] or want["interval_seconds"])
                        else "one_time"))
                    inst.schedule_notification_row(r["id"])
                run.replaced(what)
            else:
                run.report["kept"].append({"what": what, "reason": "edited locally", "path": "", "new_path": ""})


def _reaches_anyone(item, members: list[dict]) -> bool:
    """Whether a template item is seeded for someone: an agent's own, or a
    member's when it is created for new users and their role takes it (the
    seeders' own filters). One that reaches nobody is never named as added
    or removed."""
    from core.session.visibility import SCOPE_AGENT
    if item.scope == SCOPE_AGENT:
        return True
    return bool(item.auto_create_for_new_users) and any(
        not item.roles or m["agent_role"] in item.roles for m in members)


def notif_fields(item) -> dict:
    """A template notification's fields an update moves: title, body, schedule."""
    return {
        "title": item.title, "body": item.body,
        "schedule": item.cron if item.schedule_kind == "cron" else None,
        "interval_seconds": item.interval_seconds if item.schedule_kind == "interval" else None,
        "run_at": item.run_at if item.schedule_kind == "run_at" else None,
    }


def trigger_fields(item) -> dict:
    """A template trigger's fields an update moves onto its paired task
    rows: the prompt and the name."""
    return {"prompt": item.prompt, "name": f"[trigger] {item.description or item.slug}"}


def task_groups(item) -> tuple[dict, ...]:
    """A template task's row fields in the groups an update judges apart:
    the text and the clock, the model and the engine, the notification
    mode, the permission mode, the timeout."""
    return (
        {
            "prompt": item.prompt, "name": item.description or item.slug,
            "schedule": item.cron if item.schedule_kind == "cron" else None,
            "interval_seconds": item.interval_seconds if item.schedule_kind == "interval" else None,
            "run_at": item.run_at if item.schedule_kind == "run_at" else None,
        },
        {"override_model": item.override_model or "", "override_execution_path": item.layer or ""},
        {"notification_mode": item.notification_mode},
        {"permission_mode": item.permission_mode},
        {"timeout_seconds": item.timeout_seconds},
    )


def _merge_trigger_rows(run: _Run, trig, prev_trig, rows: list[dict], what: str) -> None:
    """A template trigger's paired task rows against the new version: the
    prompt a person did not change takes the new one, and so does who is
    told, as on a task; a person's change is kept."""
    from storage.automation import db_tasks
    for r in rows:
        changes: dict = {}
        kept = False
        if str(r.get("prompt") or "") != trig.prompt:
            if prev_trig is not None and str(r.get("prompt") or "") == prev_trig.prompt:
                changes.update(trigger_fields(trig))
            else:
                kept = True
        aud_changes, aud_kept = _audience_change(r, trig, prev_trig)
        changes.update(aud_changes)
        kept = kept or aud_kept
        if changes:
            if run.apply:
                db_tasks.update_dynamic_task(r["id"], changes)
            run.replaced(what)
        if kept:
            run.report["kept"].append({"what": what, "reason": "edited locally", "path": "", "new_path": ""})
        if not changes and not kept:
            run.same()


def _audience_group(item) -> dict:
    """A template task's audience as its own group, empty when the template
    names none (an update then never changes the row's)."""
    return {"notify_audience": item.audience} if item.audience else {}


def _untouched_audiences(prev) -> tuple[str, ...]:
    """What a seeded row holds when nobody changed its audience since the
    installed version: that version's value; the seeder's default when it
    named none; the migration's or the seeder's for a record from before
    1.9.1 (it carries no audience at all)."""
    if prev.audience is None:
        return (roles.VIEWER, roles.EDITOR)
    return (prev.audience or roles.EDITOR,)


def _audience_change(row: dict, item, prev) -> tuple[dict, bool]:
    """``(changes, kept)`` for a seeded row's audience: a template that
    names one moves a row nobody changed; a person's choice is kept."""
    new_aud = _audience_group(item)
    if not new_aud or _row_holds(row, new_aud):
        return {}, False
    if prev is not None and row.get("notify_audience") in _untouched_audiences(prev):
        return new_aud, False
    return {}, True


def _field_value(key: str, value) -> str:
    text = str(value or "")
    # The boot walk rewrites a retired pin to its successor: not an edit.
    return config.live_model_id(text) if key == "override_model" else text


def _row_holds(row: dict, fields: dict) -> bool:
    return all(_field_value(k, row.get(k)) == _field_value(k, v) for k, v in fields.items())


def _merge_task_row(run: _Run, row: dict, item, prev, what: str) -> None:
    """One seeded task row against the new version, group by group: a
    group the row still holds as the installed version wrote it takes the
    new one, a group a person changed is kept (a member's own notification
    mode never stops the next prompt from arriving)."""
    from services.community import community_agent_installer as inst
    from storage.automation import db_tasks
    changes: dict = {}
    kept = False
    new_groups = task_groups(item)
    old_groups = task_groups(prev) if prev is not None else (None,) * len(new_groups)
    for new, old in zip(new_groups, old_groups, strict=True):
        if _row_holds(row, new):
            continue
        if new.get("permission_mode") and task_fields.mode_problem(
                run.agent, row.get("override_execution_path") or None, new["permission_mode"]):
            # A template's Auto on a row a person pinned to an engine with
            # no reviewer: the row keeps its mode, the update goes on.
            kept = True
            continue
        if old is not None and _row_holds(row, old):
            changes.update(new)
        else:
            kept = True
    # Who is told: its own group, a person's choice kept.
    aud_changes, aud_kept = _audience_change(row, item, prev)
    changes.update(aud_changes)
    kept = kept or aud_kept
    if changes:
        if run.apply:
            db_tasks.update_dynamic_task(row["id"], changes)
            inst.schedule_task_row(row["id"])
        run.replaced(what if item.scope == "agent" else f"{what} of {_member_name(row.get('created_by'))}")
    if kept:
        run.report["kept"].append({"what": what, "reason": "edited locally", "path": "", "new_path": ""})
    if not changes and not kept:
        run.same()


def _member_name(sub: str | None) -> str:
    """A member as a person reads them: their name, never their id."""
    from storage import database as task_store
    return (task_store.get_username_by_sub(sub) if sub else "") or "a member"


def _piece_kind(path: Path) -> str:
    """``"file"``, ``"missing"`` or ``"other"`` (a link, a folder, anything
    a session put at the name, or a link on the way): looked at with no link
    followed, so the dry run and the apply decide the same."""
    try:
        kind = safe_fs.kind_beneath(*agent_folder.beneath_agent(path)).kind
    except OSError:
        return "other"
    return "other" if kind == "dir" else kind


def _write_dashboard(path: Path, html: str, *, exclusive: bool = False) -> bool:
    """The catalog's page beneath the agent's real folder
    (``core/agent_folder.py``): a link at the name is replaced, never
    written through, a link below the agent's folder refuses it, and
    ``exclusive`` keeps whatever is already there. False when refused."""
    try:
        safe_fs.atomic_write_beneath(*agent_folder.beneath_agent(path), html.encode("utf-8"),
                                     mkdirs=True, exclusive=exclusive)
    except OSError:
        logger.warning("template update: %s was not written", path, exc_info=True)
        return False
    return True


def _layer_dashboards(run: _Run) -> None:
    from storage import database as task_store
    base = run.baseline.get("dashboards") or {}
    old_dash = {d.slug for d in (run.old.dashboards if run.old else [])}
    src_dir = run.agent_dir / layout.CONFIG / BESIDE_DIR / "dashboards"
    # "Update this file" replaces the presser's own copy: another
    # member's kept copy is listed without it.
    presser = task_store.get_username_by_sub(run.by_sub) or ""
    for d in run.new.dashboards:
        html = run.sub(d.html or "")
        if not html.strip():
            continue
        if run.apply:
            _write_dashboard(src_dir / f"{d.slug}.html", html)
        targets: list[tuple[str, Path, str]] = []
        if d.visibility == "agent":
            targets.append(("", run.agent_dir / layout.WORKSPACE / "apps" / f"{d.slug}.html",
                            f"{layout.WORKSPACE}/apps/{d.slug}.html"))
        else:
            users_dir = run.agent_dir / layout.USERS
            for udir in sorted(p for p in users_dir.iterdir() if p.is_dir()) if users_dir.is_dir() else []:
                p = udir / layout.WORKSPACE / "apps" / f"{d.slug}.html"
                if _piece_kind(p) == "file":
                    targets.append((udir.name, p, f"{layout.user_rel(udir.name)}/{layout.WORKSPACE}/apps/{d.slug}.html"))
        for username, path, rel in targets:
            what = f"the dashboard '{d.slug}'" + (f" of {username}" if username else "")
            kind = _piece_kind(path)
            local = _read(path) if kind == "file" else None
            if kind == "other" or (kind == "file" and local is None):
                run.kept(what, "not a plain file", rel, f"dashboards/{d.slug}.html", new_text=html)
            elif local is None:
                if d.slug in old_dash:
                    run.removed(what)
                    continue
                if run.apply:
                    if not _write_dashboard(path, html, exclusive=True):
                        run.kept(what, "not a plain file", rel, f"dashboards/{d.slug}.html", new_text=html)
                        continue
                    task_store.upsert_app(run.agent, "", None, d.slug, title=d.title, rel_path=rel,
                                          actions_json="[]")
                run.added(what)
            elif local == html:
                run.same()
            elif base.get(d.slug) and _sha(local) == base[d.slug]:
                if run.apply:
                    if not _write_dashboard(path, html):
                        run.kept(what, "not a plain file", rel, f"dashboards/{d.slug}.html", new_text=html)
                        continue
                    _push(run, path)
                run.replaced(what)
            else:
                run.kept(what, "edited locally" if base.get(d.slug) else "no record of the installed version",
                         rel, f"dashboards/{d.slug}.html", new_text=html)
                if username and username != presser:
                    run.report["kept"][-1]["new_path"] = ""


async def _layer_apps(run: _Run, new_data: dict) -> None:
    """Every app of the new version through the one update of a catalog
    app's copies (``catalog_apps.update_copies``): an untouched copy takes
    the new version, an edited one is never overwritten and its card offers
    the merge, a member without a copy gets one."""
    from services.community import catalog_apps
    old_apps = {a.slug: a for a in (run.old.apps if run.old else [])}
    old_version = str(run.old_data.get("version") or "")
    members = _members(run.agent)
    trig_seen: set[str] = set()
    for item in run.new.apps:
        if item.slug not in run.app_records:
            # A lone app or another template's holds the name (``_app_records``).
            run.report["kept"].append({"what": f"the app '{item.slug}'", "reason": NAME_HELD, "path": "",
                                       "new_path": ""})
            continue
        prev = old_apps.get(item.slug)
        await catalog_apps.update_copies(
            run, item, run.app_records[item.slug], prev, mark=run.new.slug,
            origin=(run.new.slug, run.new.version), version=item.version or run.new.version,
            old_version=(prev.version if prev is not None and prev.version else old_version),
            members=members, trig_seen=trig_seen, hold=await _weekly_hold(run, item, prev))


async def _weekly_hold(run: _Run, item, prev) -> bool:
    """On the weekly road an app's new release goes live only when it changes
    the app's page alone (``catalog_auto_update.page_alone``, the lone apps'
    rule): any other release, a new app's first one included, waits on its
    card. Read before the copies move, against the stored installed copy."""
    if not run.weekly:
        return False
    if prev is None or item.dir is None:
        return True
    from services.community import template_app_seeder as seeder
    from services.community.catalog_auto_update import page_alone
    stored = seeder.seed_source_dir(run.agent, item.slug, item.visibility)
    return not await asyncio.to_thread(page_alone, stored, Path(str(item.dir)), prev)


def agent_lock(agent_slug: str) -> asyncio.Lock:
    """The lock one agent's updates take: a template's update, Browse's update
    of an app added alone and the weekly update never write one agent
    together."""
    return _agent_locks.setdefault(agent_slug, asyncio.Lock())


async def _layer_mcps(run: _Run) -> None:
    """MCPs and skill packages the new version adds cascade like an install;
    one already enabled for the agent, or with an open request for it, is
    left alone, and one the installed version required that a manager has
    since disabled stays disabled (removed locally). The platform's CORE
    MCPs are re-checked too: one the platform gained since the record was
    written (``core_mcps`` in the record; a record without the list is
    from before this rule, so every core MCP not enabled counts as new) is
    enabled the way a fresh install would — the agent's own migration to a
    new core tool, run only when a manager updates it."""
    from services.community import community_agent_installer as inst
    from services.mcp import mcp_registry
    from storage.mcp import mcp_request_store, mcp_store
    enabled = set(await asyncio.to_thread(mcp_store.get_manager_enabled_mcps, run.agent))
    open_pairs = await asyncio.to_thread(mcp_request_store.open_requests_by_pair)
    wanted, removed, packages, raises = _mcp_plan(run.agent, run.new, run.old, enabled, open_pairs)
    await _plan_skill_moves(run, packages + raises)
    core = core_to_enable(run.new, run.old_data, enabled)
    run.report["mcps"] = {"ready": [], "requested": [], "new": [m.name for m in wanted], "removed": removed,
                          "core": core}
    if run.weekly:
        # A tool the weekly update asked for and nobody turned on was never
        # the agent's, so nobody removed it.
        rows = await asyncio.to_thread(mcp_request_store.list_requests_for_agent, run.agent)
        unanswered = {r["mcp_name"] for r in rows if r.get("status") != mcp_request_store.INSTALLED}
        removed = [name for name in removed if name not in unanswered]
    for name in removed:
        run.removed(f"the MCP '{name}'")
    if not run.weekly:
        for name in core:
            run.added(f"the core MCP '{name}'")
    if run.apply and core:
        try:
            await asyncio.to_thread(mcp_registry.assign_core_mcps, run.agent, core)
        except Exception:
            logger.exception("update %s: core MCPs %s not enabled", run.agent, core)
    if run.apply:
        for p in raises:
            await _raise_one(run, p)
    if run.weekly:
        await _weekly_tools(run, wanted, packages, core)
        return
    if not wanted and not packages:
        return
    if not run.apply:
        return
    batch_id = str(uuid.uuid4())
    created_requests: list = []
    if wanted:
        cascade = await inst._cascade_required_mcps(
            mcps=wanted, source=f"community agent template '{run.new.slug}' v{run.new.version}",
            target_slug=run.agent,
            installer_user_sub=run.by_sub, installer_role=run.by_role, batch_id=batch_id)
        run.report["mcps"]["ready"] = cascade["ready_mcps"]
        run.report["mcps"]["requested"] = [r.get("mcp_name", "") if isinstance(r, dict) else str(r)
                                           for r in cascade["created_requests"]]
        created_requests = cascade["created_requests"]
    if packages:
        with contextlib.suppress(Exception):
            cascade = await inst._cascade_skill_packages(
                dataclasses.replace(run.new, skill_packages=packages), run.agent,
                installer_user_sub=run.by_sub, installer_role=run.by_role, batch_id=batch_id)
            run.report["skills"]["moved"] += cascade.get("moved", [])
            for line in cascade.get("waiting", []):
                run.report.setdefault("notes", []).append(line)
    if created_requests:
        from services.community import community_installer
        with contextlib.suppress(Exception):
            await community_installer.notify_batch_created(
                batch_id=batch_id, requester_sub=run.by_sub, target_agent_slug=run.agent,
                template_slug=run.new.slug)


async def _weekly_tools(run: _Run, wanted: list, packages: list, core: list[str]) -> None:
    """The weekly road's new tools, the version moving in every case: one a
    manager of the agent could turn on himself (the set the agent's settings
    offer, ``mcp_registry.get_visible_mcps_for_agent``) is turned on; any
    other is asked of the admins once (``_ask_admins_once``). The managers'
    notice names each by its label."""
    from services.community import community_agent_installer as inst
    from services.community.community_agents_catalog import mcp_labels
    from services.mcp import mcp_registry
    from services.notifications import notification_manager
    visible = {m.name for m in await asyncio.to_thread(mcp_registry.get_visible_mcps_for_agent, run.agent)}
    on: list[str] = list(core)
    source = f"community agent template '{run.new.slug}' v{run.new.version}"
    to_turn_on = [m for m in wanted if m.name in visible]
    if to_turn_on:
        cascade = await inst._cascade_required_mcps(
            mcps=to_turn_on, source=source, target_slug=run.agent, installer_user_sub="", installer_role="",
            batch_id=str(uuid.uuid4()))
        on += cascade["ready_mcps"]
    packages_on = [p for p in packages if p.name in visible]
    if packages_on:
        with contextlib.suppress(Exception):
            cascade = await inst._cascade_skill_packages(
                dataclasses.replace(run.new, skill_packages=packages_on), run.agent,
                installer_user_sub="", installer_role="")
            on += cascade.get("ready", [])
            run.report["skills"]["moved"] += cascade.get("moved", [])
    label = await run_db(notification_manager.agent_label, run.agent)
    asked = [name for name, kind in [(m.name, "mcp") for m in wanted if m.name not in visible]
             + [(p.name, "skill") for p in packages if p.name not in visible]
             if await _ask_admins_once(run, name, kind, f"Version {run.new.version} of {label} needs it.")]
    labels = await mcp_labels(on + asked)
    run.report["tools_on"] = [labels.get(n, n) for n in on]
    run.report["tools_asked"] = [labels.get(n, n) for n in asked]


async def _ask_admins_once(run: _Run, name: str, kind: str, reason: str) -> bool:
    """A tool the weekly update cannot turn on goes to the admins through
    the request queue, once for this tool and agent: a request that ever
    existed, open or answered, is never filed again. True when filed."""
    from services.community.mcp_request_notices import notify_request_created
    from storage.mcp import mcp_request_store
    rows = await asyncio.to_thread(mcp_request_store.list_requests_for_agent, run.agent)
    if any(r.get("mcp_name") == name for r in rows):
        return False
    try:
        row = await asyncio.to_thread(mcp_request_store.create_request, name, run.agent, "", reason, None, kind)
    except ValueError:
        return False
    with contextlib.suppress(Exception):
        await notify_request_created(row)
    return True


def _mcp_plan(agent: str, new: CommunityAgentTemplate, old: CommunityAgentTemplate | None, enabled: set[str],
              open_pairs: Container[tuple[str, str]]) -> tuple[list, list[str], list, list]:
    """What an update does with the MCPs and skill packages: the required
    MCPs it cascades, those a manager disabled (left so), the packages new
    to the template, and those whose version alone moves."""
    old_names = {m.name for m in old.mcps} if old else set()
    old_packages = {p.name for p in old.skill_packages} if old else set()
    wanted, removed = [], []
    for m in new.mcps:
        if m.name in enabled or (m.name, agent) in open_pairs:
            continue
        if m.name in old_names:
            removed.append(m.name)
            continue
        wanted.append(m)
    packages = [p for p in new.skill_packages if p.name not in old_packages]
    # A package the installed version named and the agent still has: only its
    # version moves, never an assign or a seed (one a manager removed stays so).
    raises = [p for p in new.skill_packages if p.name in old_packages and p.name in enabled]
    return wanted, removed, packages, raises


def core_to_enable(new: CommunityAgentTemplate, old_data: dict, enabled: set[str]) -> list[str]:
    """The platform's core MCPs an update enables for the agent: those the
    platform gained since the record was written (a record without the list
    is from before this rule, so every core MCP not enabled counts as new)."""
    from services.mcp import mcp_registry
    core: list[str] = []
    if new.core_mcps != "none":
        recorded = old_data.get("core_mcps")
        known = set(recorded) if isinstance(recorded, list) else None
        core = [n for n in mcp_registry.core_mcp_names()
                if n not in enabled and (known is None or n not in known)]
    return core


async def _plan_skill_moves(run: _Run, packages: list) -> None:
    """The packages an admin's update will move, named in its dialog with
    the other agents that use them; a manager's update moves one only when
    the weekly job would, so its plan names none."""
    from services.community import community_agent_installer as inst
    from services.mcp import mcp_registry
    run.report["skills"] = {"moves": [], "moved": []}
    if not roles.is_admin(run.by_role):
        return
    for p in packages:
        manifest = await asyncio.to_thread(mcp_registry.get_manifest, p.name)
        if inst.skill_below_named(p, manifest):
            run.report["skills"]["moves"].append(await inst.skill_move_line(p, manifest, run.agent))


async def _raise_one(run: _Run, package) -> None:
    from services.community import community_agent_installer as inst
    from services.mcp import mcp_registry
    manifest = None
    try:
        manifest = await asyncio.to_thread(mcp_registry.get_manifest, package.name)
        step = await inst.raise_skill_package(package, run.agent, installer_role=run.by_role, manifest=manifest)
    except Exception:
        logger.exception("update %s: the skill package %s was not moved", run.agent, package.name)
        label = getattr(manifest, "label", "") or package.name
        run.report.setdefault("notes", []).append(SKILL_NOT_MOVED.format(label=label))
        return
    if step and "moved" in step:
        run.report["skills"]["moved"].append(step["label"])
    elif step:
        run.report.setdefault("notes", []).append(step["line"])


async def _record_seen(slug: str, data: dict, template_slug: str, version: str,
                       fetched: dict[tuple[str, str], CommunityAgentTemplate | None]) -> None:
    """For an agent in two parts, what the weekly update may take: the newer
    version as the notice saw it, whole (``agents_weekly.seen_mark``). The
    same number with any part changed starts the day again. One fetch per
    template and version a sweep."""
    from services.community import agents_weekly, community_agents_catalog
    if not await asyncio.to_thread(db_personas.community_texts, slug):
        return
    key = (template_slug, version)
    if key not in fetched:
        fetched[key] = None
        try:
            template, folder = await community_agents_catalog.fetch_template(template_slug)
            fetched[key] = template
            await asyncio.to_thread(shutil.rmtree, folder, True)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError, OSError, TemplateValidationError,
                HTTPException) as exc:
            logger.info("update notice: the template %s %s could not be read: %s", template_slug, version, exc)
    template = fetched[key]
    if template is None or template.version != version:
        return
    mark = await asyncio.to_thread(agents_weekly.seen_mark, template, datetime.now(timezone.utc), slug)
    seen = data.get("seen") or {}
    if seen.get("version") == mark["version"] and seen.get("whole") == mark["whole"]:
        return
    lock = agent_lock(slug)
    if lock.locked():  # an update or a weekly take is at work: the next sweep looks again
        return
    async with lock:
        if await asyncio.to_thread(agent_store.mark_community_template, slug,
                                   str(data.get("version") or ""), "seen", mark):
            data["seen"] = mark


def _layer_default_for_new_users(run: _Run) -> None:
    block = run.new.default_for_new_users
    if not block.get("enabled"):
        return
    # The installed version asked for it already: an empty role now is an
    # admin's choice (or a creator's install that could not set it), never
    # a gap for the update to fill.
    if run.old is not None and run.old.default_for_new_users.get("enabled"):
        return
    from services.agents import shared_only_members
    row = shared_only_members.agent_row(run.agent) or {}
    if row.get("default_for_new_users_role"):
        return
    if not roles.is_admin(run.by_role) or (
            not roles.allowed_on_shared_only(block["role"])
            and shared_only_members.is_shared_only_row(row)):
        # A creator's update cannot set it; on a Shared-only agent a
        # default below the editor tier would attach people who open no chat.
        run.report["ignored_fields"].append("default_for_new_users")
        return
    if run.apply:
        agent_store.set_default_for_new_users_role(run.agent, block["role"])
    run.added("auto-attach for new users")


# ── plan and apply ──────────────────────────────────────────────────────────


def _load_old(agent: str, data: dict | None) -> CommunityAgentTemplate | None:
    """The installed version as the record keeps it, with its apps from
    the agent's records of the apps this template brought."""
    from services.community import template_app_seeder as seeder
    from storage.apps import db_catalog_apps
    if not data:
        return None
    try:
        old = load_template_from_dict(data)
    except TemplateValidationError:
        return None
    old.apps = [seeder.item_of(r) for r in db_catalog_apps.list_for_template(agent, old.slug)]
    return old


def _app_records(run: _Run, given: dict[str, dict]) -> dict[str, dict]:
    """The new version's record of each of its apps: the consent the
    presser gave, else the one the installed version's record holds (an
    unchanged app keeps its entry: the same signature, the same person; a
    changed one's stale signature no longer admits). A named app keeps its
    catalog entry and its own version, as the install wrote them."""
    from storage.apps import db_catalog_apps
    held = {r["slug"]: r for r in db_catalog_apps.list_for_template(run.agent, run.new.slug)}
    others = {r["slug"] for r in db_catalog_apps.list_for_agent(run.agent) if r["template"] != run.new.slug}
    out = {}
    for item in run.new.apps:
        if item.slug in others:
            continue
        consent = given.get(item.slug) or (held.get(item.slug) or {}).get("consent") or {}
        out[item.slug] = {"agent": run.agent, "slug": item.slug, "template": run.new.slug, "entry": item.entry,
                          "kind": item.visibility, "version": item.version or run.new.version,
                          "item": app_item_to_dict(item), "consent": dict(consent),
                          "installed_by": (held.get(item.slug) or {}).get("installed_by") or run.by_sub}
    return out


# The update's layers in order, by name: the agents catalog's review walks the same
# names. A step looks its function up when it runs.
LAYERS: tuple[tuple[str, Callable[[_Run, dict], Awaitable[Any]]], ...] = (
    ("persona", lambda run, _data: asyncio.to_thread(community_persona.layer, run)),
    ("description", lambda run, _data: asyncio.to_thread(_layer_description, run)),
    ("context", lambda run, _data: asyncio.to_thread(_layer_context, run)),
    ("setup", lambda run, _data: asyncio.to_thread(_layer_setup, run)),
    ("user_setup", lambda run, _data: asyncio.to_thread(_layer_user_setup, run)),
    ("items", lambda run, _data: asyncio.to_thread(_layer_items, run)),
    ("dashboards", lambda run, _data: asyncio.to_thread(_layer_dashboards, run)),
    ("apps", lambda run, data: _layer_apps(run, data)),  # noqa: PLW0108 — looked up when it runs
    ("checks", lambda run, data: asyncio.to_thread(community_checks.layer, run, data)),
    ("tools", lambda run, _data: _layer_mcps(run)),
    ("default_for_new_users", lambda run, _data: asyncio.to_thread(_layer_default_for_new_users, run)),
)


async def _run_layers(run: _Run, new_data: dict) -> dict:
    for _name, step in LAYERS:
        await step(run, new_data)
    return run.report


async def plan(agent_slug: str, by_sub: str, by_role: str) -> dict:
    """What an update would do, without writing: the report per piece plus
    the consent lines of the new version's apps and checks."""
    row = await asyncio.to_thread(agent_store.get_agent, agent_slug)
    if not row:
        raise HTTPException(404, "no such agent")
    template, folder, _entry = await _fetch_new(row)
    try:
        from services.community import (
            catalog_apps,
            community_agent_installer as inst,
            template_app_seeder,
        )
        template, pin_notes = await asyncio.to_thread(inst.resolve_task_pins, agent_slug, template)
        old_data = await asyncio.to_thread(agent_store.get_community_template_data, agent_slug) or {}
        old = await asyncio.to_thread(_load_old, agent_slug, old_data)
        run = _Run(agent=agent_slug, agent_dir=config.get_agent_dir(agent_slug), new=template,
                   old=old, old_data=old_data, baseline=old_data.get("baseline") or {},
                   apply=False, by_sub=by_sub, by_role=by_role, loop=asyncio.get_running_loop())
        run.report["task_pins_dropped"] = pin_notes
        run.app_records = await asyncio.to_thread(_app_records, run, {})
        new_data = template_to_persistable_dict(template, agent_slug=agent_slug)
        new_data["consent"] = {"checks": dict((old_data.get("consent") or {}).get("checks") or {})}
        report = await _run_layers(run, new_data)
        proven = template.checked is not None
        return {
            "agent_slug": agent_slug, "from_version": str(row.get("community_template_version") or ""),
            "to_version": template.version, "template_slug": template.slug,
            "display_name": template.display_name, **report,
            **await asyncio.to_thread(template_app_seeder.consent_lines, agent_slug, template, run.old),
            "consent_scope": await asyncio.to_thread(catalog_apps.scope_now, by_sub, agent_slug, proven),
            "has_baseline": bool(run.baseline),
        }
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def apply(agent_slug: str, by_sub: str, by_role: str, *, from_version: str,
                app_consent: dict[str, str] | None, check_consent: dict[str, str] | None,
                persona_sha256: str, server_consent: list[str] | None = None,
                consent_scope: str | None = None) -> dict:
    """Start the update as a job: ``{job_id}``; 409 when the agent is not
    at ``from_version`` any more, an update is already running, the
    catalog's persona is not the one the plan showed (``persona_sha256``),
    or the box's ``consent_scope`` is wider than this download gives
    (``catalog_apps.update_reach``). Until the job starts, any failure
    frees the slot and removes the download."""
    row = await asyncio.to_thread(agent_store.get_agent, agent_slug)
    if not row:
        raise HTTPException(404, "no such agent")
    if str(row.get("community_template_version") or "") != from_version:
        raise HTTPException(409, f"already at {row.get('community_template_version') or 'another version'}")
    lock = agent_lock(agent_slug)
    if lock.locked() or (_jobs.get(agent_slug) or {}).get("status") in ("starting", "running"):
        raise HTTPException(409, "an update of this agent is already running")
    # The slot is taken before the fetch: a second press during the download
    # is refused, not queued behind the first.
    job_id = uuid.uuid4().hex[:12]
    _jobs[agent_slug] = {"id": job_id, "status": "starting", "started_at": datetime.now(timezone.utc).isoformat(),
                         "by": by_sub, "to_version": "", "report": None, "error": ""}
    folder: Path | None = None
    try:
        template, folder, _entry = await _fetch_new(row)
        from services.community import catalog_apps
        said = consent_scope if app_consent else None
        reach = await asyncio.to_thread(catalog_apps.update_reach, by_sub, agent_slug, template.checked, said)
        if db_personas.sha256(template.prompt_md) != persona_sha256 or reach is None:
            raise HTTPException(409, catalog_apps.SCOPE_CHANGED if reach is None else community_persona.CATALOG_CHANGED)
    except BaseException:
        _jobs.pop(agent_slug, None)
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        raise
    _jobs[agent_slug].update(status="running", to_version=template.version)

    async def _job() -> None:
        async with lock:
            try:
                now_row = await asyncio.to_thread(agent_store.get_agent, agent_slug) or {}
                if str(now_row.get("community_template_version") or "") != from_version:
                    raise RuntimeError(f"the agent moved to {now_row.get('community_template_version') or 'another version'} "
                                       "before this update ran")
                report = await _apply_now(agent_slug, template, by_sub, by_role,
                                          app_consent=app_consent, check_consent=check_consent,
                                          server_consent=server_consent, reach=reach)
                _jobs[agent_slug].update(status="done", report=report,
                                         finished_at=datetime.now(timezone.utc).isoformat())
                await _notify_report(agent_slug, by_sub, report)
            except Exception as e:
                logger.exception("template update of %s failed", agent_slug)
                _jobs[agent_slug].update(status="failed", error=str(e),
                                         finished_at=datetime.now(timezone.utc).isoformat())
                await _notify_failed(agent_slug, by_sub, str(e))
            finally:
                shutil.rmtree(folder, ignore_errors=True)

    _jobs[agent_slug]["task"] = background.spawn(_job(), name=f"update-{agent_slug}", owner="agent-updater",
                                                at_stop=background.FINISH)
    return {"job_id": job_id, "to_version": template.version}


async def _apply_now(agent_slug: str, template: CommunityAgentTemplate, by_sub: str, by_role: str, *,
                     app_consent: dict[str, str] | None, check_consent: dict[str, str] | None,
                     server_consent: list[str] | None = None, weekly: bool = False,
                     reach: dict[str, Any] | None = None) -> dict:
    from services.community import (
        community_agent_installer as inst,
        template_app_seeder as seeder,
    )
    # The new version's task pins as this agent runs them, before the run
    # compares and the record keeps them.
    template, pin_notes = await asyncio.to_thread(inst.resolve_task_pins, agent_slug, template)
    old_data = await asyncio.to_thread(agent_store.get_community_template_data, agent_slug) or {}
    old = await asyncio.to_thread(_load_old, agent_slug, old_data)
    run = _Run(agent=agent_slug, agent_dir=config.get_agent_dir(agent_slug), new=template,
               old=old, old_data=old_data, baseline=old_data.get("baseline") or {},
               apply=True, by_sub=by_sub, by_role=by_role, loop=asyncio.get_running_loop(), weekly=weekly)
    run.report["task_pins_dropped"] = pin_notes
    # The new record, with the presser's consent for the new version's
    # checks over the old consent, and each app's record with its consent
    # (an unchanged item keeps its entry: the same signature, the same person).
    new_data = template_to_persistable_dict(template, agent_slug=agent_slug)
    inst.stamp_core_mcps(new_data, template)
    _ignored, given = await asyncio.to_thread(seeder.record_consent, new_data, template, app_consent, check_consent,
                                              by_sub, agent=agent_slug, servers=server_consent, **(reach or {}))
    for key, entry in ((old_data.get("consent") or {}).get("checks") or {}).items():
        new_data["consent"]["checks"].setdefault(key, entry)
    run.app_records = await asyncio.to_thread(_app_records, run, given)
    # Each copy's lineage, judged against the version it holds, before any
    # copy or record moves.
    from services.community import catalog_apps
    from storage.apps import db_catalog_apps
    for record in await asyncio.to_thread(db_catalog_apps.list_for_template, agent_slug, template.slug):
        await asyncio.to_thread(catalog_apps.write_lineages, agent_slug, record)
    try:
        report = await _run_layers(run, new_data)
        await move_version(agent_slug, template, new_data, run)
    except Exception as exc:
        raise UpdateFailed(exc, run.report) from exc
    await community_persona.finish_move(run)
    report["from_version"] = str(old_data.get("version") or "")
    report["to_version"] = template.version
    report["agent_slug"] = agent_slug
    return report


async def move_version(agent_slug: str, template: CommunityAgentTemplate, new_data: dict, run: _Run) -> None:
    """The end of an update, after its layers: the apps' records, then the
    record, the persona's community texts and the version in one write."""
    # The version moves LAST: what was applied above stands on its own, and
    # the apps' records move with it.
    from storage.apps import db_catalog_apps
    await asyncio.to_thread(db_catalog_apps.replace_template_rows, agent_slug, template.slug,
                            list(run.app_records.values()))
    await asyncio.to_thread(agent_store.move_template_version, agent_slug, new_data, template.version,
                            run.persona_rows, run.by_sub)


NAME_HELD = "not added, the agent has another app of that name"
TAKE_ON_THE_CARD = "An app takes its new version from its own card: update, merge or replace it there."


async def take(agent_slug: str, new_path: str, by_sub: str, by_role: str) -> dict:
    """"Update this file" for a piece the update kept: the copy stored
    beside it replaces the live piece through the same writers."""
    from services.community import template_app_seeder as seeder
    from storage import database as task_store
    agent_dir = config.get_agent_dir(agent_slug)
    try:
        parts = normalize_rel_path(new_path).split("/") if not new_path.startswith("/") else []
    except PathOutsideRoot:
        parts = []
    if len(parts) < 4 or parts[0] != layout.CONFIG or parts[1] != BESIDE_DIR:
        raise HTTPException(400, "not a stored new version")
    version = parts[2]
    rel = Path(*parts[3:])
    src = agent_dir / layout.CONFIG / BESIDE_DIR / version / rel
    if not seeder.unlinked(src, agent_dir):
        raise HTTPException(400, "not a stored new version")
    data = await asyncio.to_thread(agent_store.get_community_template_data, agent_slug) or {}
    template = await asyncio.to_thread(_load_old, agent_slug, data)
    run = _Run(agent=agent_slug, agent_dir=agent_dir, new=template, old=None, old_data=data,
               baseline={}, apply=True, by_sub=by_sub, by_role=by_role,
               loop=asyncio.get_running_loop()) if template else None
    head = rel.parts[0]
    if head in ("apps", "user-apps"):
        # An app's new version comes through its card (services/apps/app_follow.py):
        # the update, the merge or the catalog's version in its place.
        raise HTTPException(409, TAKE_ON_THE_CARD)
    if head == "checks" and len(rel.parts) >= 3:
        folder = src.parent
        try:
            raw = _read(seeder.guard(agent_dir, folder / "check.json"))
            if raw is None:
                raise FileNotFoundError(folder / "check.json")
            doc = json.loads(raw)
            if not isinstance(doc, dict):
                raise ValueError("check.json must hold an object")
        except (OSError, ValueError) as exc:
            raise HTTPException(404, "the stored copy is gone") from exc
        script_name = (doc.get("script") or {}).get("run") if isinstance(doc.get("script"), dict) else None
        if script_name and not seeder.unlinked(folder / str(script_name), agent_dir):
            raise HTTPException(400, "not a stored new version")
        script = _read(folder / script_name) if script_name else None
        return await asyncio.to_thread(community_checks.take, agent_slug, data, version, rel.parts[1], doc, script)
    text = _read(src)
    if text is None:
        raise HTTPException(404, "the stored copy is gone")
    if str(rel) == "user-setup.md":
        dest = agent_dir / layout.CONFIG / "user-setup.md"
    elif str(rel) == "setup.md":
        dest = agent_dir / layout.CONFIG / layout.CONTEXT / "setup.md"
    elif head == layout.CONTEXT and len(rel.parts) >= 2:
        dest = agent_dir / layout.CONFIG / layout.CONTEXT / Path(*rel.parts[1:])
    elif head == "dashboards" and len(rel.parts) == 2:
        # A per-user dashboard's stored copy replaces the caller's own copy,
        # never the shared file.
        slug = rel.parts[1].removesuffix(".html")
        d = next((x for x in (template.dashboards if template else []) if x.slug == slug), None)
        if d is not None and d.visibility != "agent":
            username = await asyncio.to_thread(task_store.get_username_by_sub, by_sub) or ""  # type: ignore[arg-type]  # mypy solves to_thread's result from the "or" context (str) and then refuses the str | None callable
            dest = layout.user_dir(agent_dir, username) / layout.WORKSPACE / "apps" / rel.parts[1]
            if not username or _piece_kind(dest) != "file":
                raise HTTPException(400, "you have no personal copy to replace")
        else:
            dest = agent_dir / layout.WORKSPACE / "apps" / rel.parts[1]
    else:
        raise HTTPException(400, "not a piece an update keeps")
    if not seeder.unlinked(dest, agent_dir):
        raise HTTPException(400, f"{dest.relative_to(agent_dir).as_posix()} is reached through a link")
    try:
        await asyncio.to_thread(_write, dest, text)
    except safe_fs.SafeFsError as exc:
        raise HTTPException(400, f"{dest.relative_to(agent_dir).as_posix()} is reached through a link") from exc
    except IsADirectoryError as exc:
        raise HTTPException(400, f"{dest.relative_to(agent_dir).as_posix()} is a folder: remove it first") from exc
    if run is not None:
        _push(run, dest)
    return {"status": "replaced", "path": dest.relative_to(agent_dir).as_posix()}


# ── notifications ───────────────────────────────────────────────────────────


def _report_words(report: dict) -> str:
    bits = []
    if report.get("replaced"):
        bits.append(f"{len(report['replaced'])} updated")
    if report.get("added"):
        bits.append(f"{len(report['added'])} added")
    kept = [k for k in report.get("kept") or [] if k.get("reason") != REMOVED]
    removed = len(report.get("kept") or []) - len(kept)
    changed = sum(1 for k in kept if k.get("reason") in CHANGED_REASONS)
    if changed:
        bits.append(f"{changed} not updated, because you changed them")
    if len(kept) > changed:
        bits.append(f"{len(kept) - changed} not updated")
    if removed:
        bits.append(f"{removed} left out (removed locally)")
    if report.get("pending_apps"):
        bits.append(f"{len(report['pending_apps'])} app release(s) wait for approval on their cards")
    if report.get("offered_checks"):
        bits.append(f"{len(report['offered_checks'])} check(s) offered, not mandatory")
    return "; ".join(bits) or "nothing needed changing"


async def _notify_report(agent_slug: str, by_sub: str, report: dict) -> None:
    from services.notifications import notification_manager
    with contextlib.suppress(Exception):
        label = await run_db(notification_manager.agent_label, agent_slug)
        await notification_manager.fire_notification(
            title=f"{label} updated to {report.get('to_version')}",
            body=_report_words(report) + ".", severity="success", scope="user", target=by_sub,
            source="community_agent", source_id=agent_slug, href=f"/agents/{agent_slug}/config")


async def _notify_failed(agent_slug: str, by_sub: str, error: str) -> None:
    from services.notifications import notification_manager
    with contextlib.suppress(Exception):
        label = await run_db(notification_manager.agent_label, agent_slug)
        await notification_manager.fire_notification(
            title=f"The update of {label} failed",
            body=f"{error[:300]}. What was applied stands. Press Update again to go on.",
            severity="warning", scope="user", target=by_sub,
            source="community_agent", source_id=agent_slug, href=f"/agents/{agent_slug}/config")


#: The daily notice of an agent the weekly update will take by itself: the
#: day's wait, and the weekly run after it, are at most eight days.
BY_ITSELF = "If nobody updates it first, it updates by itself within about a week."


async def maybe_notify_updates() -> int:
    """Once a day: the managers of every installed agent whose template has
    a newer catalog version hear about it, once per new version."""
    global _last_notify_sweep
    from services.community import agents_weekly
    now = time.monotonic()
    if now - _last_notify_sweep < NOTIFY_SWEEP_S:
        return 0
    _last_notify_sweep = now
    from services.community import community_agents_catalog
    from services.notifications import notification_manager
    try:
        registry = await community_agents_catalog.fetch_registry()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError):
        return 0
    entries = {e.get("slug"): e for e in registry.get("agents", [])}
    told = 0
    fetched: dict[tuple[str, str], CommunityAgentTemplate | None] = {}
    for slug, info in (await installed_versions()).items():
        entry = entries.get(info["template"])
        row = {"community_template": info["template"], "community_template_version": info["version"]}
        found = detect(row, entry)
        if not found["update_available"]:
            continue
        lock = _agent_locks.get(slug)
        if lock is not None and lock.locked():
            continue                  # an update is writing the record now
        data = await asyncio.to_thread(agent_store.get_community_template_data, slug) or {}
        if data:
            await _record_seen(slug, data, info["template"], found["catalog_version"], fetched)
        if not data or data.get("update_notified") == found["catalog_version"]:
            continue
        label = slug
        with contextlib.suppress(Exception):
            label = await run_db(notification_manager.agent_label, slug)
        have = f" You have {found['installed_version']}." if found["installed_version"] else ""
        template = fetched.get((info["template"], found["catalog_version"]))
        by_itself = template is not None and await asyncio.to_thread(
            agents_weekly.takes_by_itself, slug, data, template, entry or {})
        told += await notification_manager.tell_agent_managers(
            slug, title=f"A new version of {label} is ready",
            body=f"Version {found['catalog_version']}.{have} Open the agent's settings to see what changes "
                 f"and to update." + (f" {BY_ITSELF}" if by_itself else ""),
            source="community_agent", href=f"/agents/{slug}/config")
        # The mark lands on the record as it is now: an update that saved
        # a new record while the notices went out keeps it.
        await asyncio.to_thread(agent_store.mark_community_template, slug, str(data.get("version") or ""),
                                "update_notified", found["catalog_version"])
    return told

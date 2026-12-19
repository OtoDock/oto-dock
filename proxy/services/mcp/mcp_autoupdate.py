"""Weekly automatic MCP updates.

When ``mcp_auto_update_enabled`` is on (default), once a week in a low-traffic
window this applies every available **community-MCP** update:

  * stdio (npm/pypi) MCPs update immediately — running sessions keep their
    already-spawned subprocess, new sessions get the new version (graceful by
    construction), so there is nothing to defer — to the newest release public
    for ``mcp_updater.RELEASE_MIN_AGE`` (seven days): a younger one waits for a
    later run or an admin's Update.
  * git+ MCPs are built when the catalog pins the new ref to a full commit,
    at once (the catalog's bump is a reviewed change, so no waiting period);
    a tag or branch ref is never built unattended (it can move upstream with
    no catalog change) and its offer waits. A failed build keeps the old
    install (the installer's rollback) and is recorded ``failed``; paired
    machines rebuild at their next sync.
  * docker MCPs share one long-lived container that a force-recreate would
    disrupt, so each is updated only when no live session holds it
    (``mcp_updater.mcp_in_use``); busy ones are deferred and re-checked, and if
    still busy after the overall timeout they are skipped this cycle (logged
    ``skipped_in_use``, retried next week — never a failure).

Skill packages ride their own switch (``mcp_updater.SKILLS_SWITCH``) and their
own last run (``SKILLS_LAST_RUN_KEY``), so they never wait for a compute
machine: a version that changes nothing but its skills' text is taken; one
that changes more, or makes a skill load in every chat, waits for an admin
(recorded ``waits_for_admin``, the admins told once per package and version).

Every per-MCP result is logged (``storage/mcp/mcp_autoupdate_store``) for the admin
run-history card; admins get ONE notification only if something failed, plus
one notice per new source change (``_record_source_change``). On T3
(cloud) docker MCPs are managed centrally and excluded by
``mcp_updater.community_targets`` — the job is a clean no-op for them.

An MCP whose install dir carries ``mcp_updater.HOLD_MARKER`` (``.hold``) is
skipped entirely (logged + recorded ``held``). An install AHEAD of the catalog
(detection ``reason: ahead``) is left alone without a marker: the job never
moves an install backwards; the admin reverts one on purpose from the page.

Scheduling: ``maybe_run_weekly`` is polled every 60s by the boot's job
``registry-sweep``. It gates on a PERSISTED wall-clock last-run (not an in-memory monotonic
clock, which would re-fire on every restart) plus a weekday/hour window in the
platform timezone, with a catch-up for installs that are down during the window.
The actual run is launched as a background task so the long defer loop never
blocks the sweep loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime

from core.background import spawn
from services.community import catalog_trust
from services.infra import weekly_window
from services.mcp import (
    mcp_installer,
    mcp_manifest_types as _mt,
    mcp_registry,
    mcp_updater,
)
from storage.mcp import mcp_autoupdate_store as log_store

logger = logging.getLogger("otodock.mcp-autoupdate")

# Scheduling (module-level so tests can monkeypatch).
LAST_RUN_KEY = "mcp_auto_update_last_run"
SKILLS_LAST_RUN_KEY = "community_skills_auto_update_last_run"

# Defer loop for in-use docker MCPs.
DEFER_RECHECK_S = 300              # re-check busy MCPs every 5 min
DEFER_TIMEOUT_S = 4 * 3600         # give up after 4h → skipped_in_use

# Serializes a run against itself (a second weekly tick, or a manual trigger).
_run_lock = asyncio.Lock()

# The first tick after a start settles what a restart interrupted (a source
# switch left in ``switching``, an install backup left beside its folder),
# whatever the auto-update setting says.
_reconciled = False
#: The weekly run was skipped for want of a compute machine (said once).
_skipped_for_machine = False


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------

def _now_utc() -> datetime:
    return weekly_window.now_utc()


def _set_last_run(dt: datetime, key: str = LAST_RUN_KEY) -> None:
    weekly_window.set_last_run(key, dt)


def _is_due(now_utc: datetime, key: str = LAST_RUN_KEY) -> tuple[bool, bool]:
    return weekly_window.is_due(key, now_utc)


def last_run_at() -> str:
    """The newest weekly run of either kind: the run the card's status line
    reads the log's newest rows against. Blocking."""
    runs = [weekly_window.last_run_at(key) for key in (LAST_RUN_KEY, SKILLS_LAST_RUN_KEY)]
    newest = max((at for at in runs if at is not None), default=None)
    return newest.isoformat() if newest else ""


#: How many lines of the update history the card lists.
HISTORY_LINES = 100


def history_lines(limit: int = HISTORY_LINES) -> list[dict]:
    """The update history the card lists, newest first: what the automatic
    updates changed, and why a version waits, for tools, skills, apps and
    agents alike. A line written before the log knew kinds is a tool or a
    skill, as its manifest says. Blocking."""
    out = []
    for row in log_store.recent_runs(limit, kinds=None):
        if row["status"] == log_store.STATUS_NO_CHANGE:
            continue
        kind, label = row.get("kind") or "", row.get("label") or ""
        if not kind:
            manifest = mcp_registry.get_manifest(row["mcp_name"])
            kind = log_store.KIND_SKILL if manifest is not None and manifest.category == "skill" \
                else log_store.KIND_TOOL
            label = label or (manifest.label if manifest is not None else "")
        out.append({"ts": row["ts"], "kind": kind, "name": label or row["mcp_name"],
                    "from_version": row["old_version"], "to_version": row["new_version"],
                    "status": row["status"], "why": row["error"]})
    return out


def _kind_ready(now: datetime, key: str) -> bool:
    due, overdue = _is_due(now, key)
    return due and (overdue or weekly_window.in_window(now))


async def maybe_run_weekly() -> None:
    """Polled every 60s by the boot's job ``registry-sweep``. Launches the weekly
    run as a background task when enabled, due, and inside the window (or
    overdue). Never blocks the caller — the two gate reads and the slot claim
    are store calls, so they run off the loop (run_db): this is a periodic
    drumbeat, exactly the class that froze the proxy on 2026-09-03."""
    from storage.pg import run_db
    global _reconciled
    if not _reconciled:
        from services.community import mcp_source_swap
        try:
            await mcp_source_swap.reconcile_interrupted()
            _reconciled = True
        except Exception:
            logger.exception("mcp autoupdate: the start reconcile failed; retried next tick")
    if _run_lock.locked():
        return
    now = _now_utc()
    mcps = await run_db(mcp_updater.auto_update_enabled) and await run_db(_kind_ready, now, LAST_RUN_KEY)
    skills = (await run_db(mcp_updater.skills_auto_update_enabled)
              and await run_db(_kind_ready, now, SKILLS_LAST_RUN_KEY))
    if mcps:
        # An update's build runs on a compute machine: with none connected the
        # tool rows are skipped, said once, and stay due for when one is back.
        # A skill row is files only and does not wait with them.
        global _skipped_for_machine
        from core.remote.satellite_connection import get_connection_manager
        if not get_connection_manager().building_machine():
            if not _skipped_for_machine:
                logger.info("mcp autoupdate: no compute machine is connected, the weekly run waits for one")
            _skipped_for_machine = True
            mcps = False
        else:
            _skipped_for_machine = False
    if not (mcps or skills):
        return
    # Claim each kind's slot up front so the next 60s tick sees "not due" even
    # while the run (incl. the multi-hour defer loop) is still in flight.
    if mcps:
        await run_db(_set_last_run, now, LAST_RUN_KEY)
    if skills:
        await run_db(_set_last_run, now, SKILLS_LAST_RUN_KEY)
    spawn(_run_guarded(trigger="auto", mcps=mcps, skills=skills), name="run_guarded", owner="mcp_autoupdate")


async def _run_guarded(trigger: str, *, mcps: bool = True, skills: bool = True) -> None:
    try:
        await run_auto_update(trigger=trigger, mcps=mcps, skills=skills)
    except Exception:
        logger.exception("mcp autoupdate: run failed")


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

async def run_auto_update(trigger: str = "auto", *, mcps: bool = True, skills: bool = True) -> dict:
    """Detect + apply available community-MCP (``mcps``) and skill-package
    (``skills``) updates. Returns a summary dict.

    Holds ``_run_lock`` so two runs never overlap. Each MCP is handled in its own
    try/except — a single failure (network, build) is logged and the run
    continues.
    """
    async with _run_lock:
        run_id = uuid.uuid4().hex
        logger.info("mcp autoupdate run %s starting (trigger=%s)", run_id, trigger)

        targets = {m.name: m for m in mcp_updater.community_targets(mcps=mcps, skills=skills)}
        try:
            detected = await mcp_updater.detect_available_updates()
        except Exception:
            logger.exception("mcp autoupdate: detection failed")
            detected = {"updates": {}}
        updates = {
            name: info for name, info in (detected.get("updates") or {}).items()
            if name in targets
        }

        counts = {
            log_store.STATUS_UPDATED: 0, log_store.STATUS_NO_CHANGE: 0,
            log_store.STATUS_SKIPPED_IN_USE: 0, log_store.STATUS_FAILED: 0,
            log_store.STATUS_HELD: 0, log_store.STATUS_NEEDS_APPROVAL: 0,
            log_store.STATUS_WAITS_FOR_ADMIN: 0,
        }
        failed: list[tuple[str, str]] = []  # (mcp_name, error)
        waiting: list[tuple[str, str, str]] = []  # (package, version, the admins' line)

        # stdio (npm/pypi) MCPs — update immediately, no defer.
        pending_docker: list[str] = []
        for name, info in updates.items():
            reason = info.get("reason")
            if reason == "source":
                # The catalog source changed: the job never applies it. It is
                # recorded for the run history and the admins are told once
                # per pair; the switch is theirs (mcp_source_swap).
                await _record_source_change(run_id, name, info, targets[name], trigger)
                counts[log_store.STATUS_NEEDS_APPROVAL] += 1
                continue
            if reason == "switched":
                continue
            # A local hold marker excludes the MCP from the automatic converge
            # (out-of-band deploy running ahead of the catalog); recorded in the
            # run history so a forgotten hold stays visible week after week.
            if mcp_updater.is_held(targets[name]):
                logger.warning(
                    "mcp autoupdate: %s is HELD (%s present) — skipping "
                    "converge %s → %s", name, mcp_updater.HOLD_MARKER,
                    info.get("current", "?"), info.get("latest", "?"),
                )
                _record(run_id, name, targets[name],
                        info.get("current", ""), info.get("latest", ""),
                        log_store.STATUS_HELD, "", trigger)
                counts[log_store.STATUS_HELD] += 1
                continue
            if info.get("reason") == "ahead":
                logger.info(
                    "mcp autoupdate: %s installed %s is ahead of the catalog %s; "
                    "left alone", name, info.get("current", "?"),
                    info.get("latest", "?"),
                )
                continue
            if mcp_updater._is_git(targets[name]):
                if not info.get("pinned_commit"):
                    # A tag or a branch can move upstream with no catalog
                    # change: never built unattended (the offer stays).
                    logger.info(
                        "mcp autoupdate: %s's catalog source pins no commit; %s → %s "
                        "is left for an admin", name, info.get("current", "?"), info.get("latest", "?"),
                    )
                    continue
                logger.info(
                    "mcp autoupdate: building %s from %s to the catalog's commit %s (%s → %s)",
                    name, _git_ref(targets[name]), str(info.get("catalog_ref") or "?")[:12],
                    info.get("current", "?"), info.get("latest", "?"),
                )
                status, err = await _update_and_record(run_id, name, info, targets[name], trigger)
                counts[status] = counts.get(status, 0) + 1
                if status == log_store.STATUS_FAILED:
                    failed.append((name, err))
                continue
            if _waits(info):
                logger.info(
                    "mcp autoupdate: %s %s waits for its release to settle "
                    "(applies after %s)", name, info.get("latest", "?"),
                    info.get("auto_after") or "an admin's Update",
                )
                continue
            if _mt.is_container(targets[name].server):
                pending_docker.append(name)
                continue
            status, err = await _update_and_record(run_id, name, info, targets[name], trigger)
            counts[status] = counts.get(status, 0) + 1
            if status == log_store.STATUS_FAILED:
                failed.append((name, err))
            elif status == log_store.STATUS_WAITS_FOR_ADMIN:
                waiting.append((name, info.get("latest", ""), err))

        # docker MCPs — update the free ones now, wait out the busy ones.
        if pending_docker:
            await _process_docker_with_defer(
                run_id, pending_docker, updates, targets, trigger, counts, failed,
            )

        if failed:
            await _notify_failures(run_id, failed)
        if waiting:
            from services.community import skills_installer
            try:
                await skills_installer.tell_admins_waiting(waiting)
            except Exception:
                logger.exception("mcp autoupdate: the admins were not told which skills wait")

        logger.info(
            "mcp autoupdate run %s done: %s updated, %s failed, %s skipped(in-use), "
            "%s held, %s needing approval, %s no-change", run_id,
            counts[log_store.STATUS_UPDATED], counts[log_store.STATUS_FAILED],
            counts[log_store.STATUS_SKIPPED_IN_USE], counts[log_store.STATUS_HELD],
            counts[log_store.STATUS_NEEDS_APPROVAL], counts[log_store.STATUS_NO_CHANGE],
        )
        return {"run_id": run_id, "counts": counts}


async def _record_source_change(run_id, name, info, manifest, trigger) -> None:
    """Record a pending source change as ``needs_approval`` and tell the
    admins once per pair: the row carries the mark, and a new pair clears it
    (``mcp_update_state_store.upsert_pending_source_change``). The row is
    taken from the store; when the detection result carries a change the
    store does not (a faked detection, a dismiss racing the run), the row is
    written from it first."""
    from storage.mcp import mcp_update_state_store as state_store
    change = info.get("source_change") or {}
    to_url = (change.get("to") or {}).get("url") or info.get("latest", "")
    _record(run_id, name, manifest, info.get("current", ""),
            to_url, log_store.STATUS_NEEDS_APPROVAL, "", trigger)
    try:
        row = await asyncio.to_thread(state_store.get_source_change, name)
        if row is None:
            src, dst = change.get("from") or {}, change.get("to") or {}
            row = await asyncio.to_thread(state_store.upsert_pending_source_change, name, {
                "from_kind": src.get("kind", ""), "from_identity": src.get("identity", ""),
                "from_url": src.get("url", ""), "from_runtime": src.get("runtime", ""),
                "to_kind": dst.get("kind", ""), "to_identity": dst.get("identity", ""),
                "to_url": dst.get("url", ""), "to_runtime": dst.get("runtime", ""),
                "to_version": dst.get("version", ""),
                "to_manifest_hash": change.get("to_manifest_hash", ""),
                "declared": bool(change.get("declared")), "plan": change.get("plan") or {},
            })
        if row.get("status") != state_store.STATUS_PENDING or row.get("notified_at"):
            return
        await _notify_source_change(name, row)
        await asyncio.to_thread(state_store.mark_source_change_notified, name)
    except Exception:
        logger.exception("mcp autoupdate: the source-change notification of %s failed", name)


async def _notify_source_change(name: str, row: dict) -> None:
    from services.notifications import notification_manager
    declared = bool(row.get("declared"))
    body = (
        f"The catalog source of **{name}** changed from `{row.get('from_url', '')}` "
        f"to `{row.get('to_url', '')}`. "
    )
    body += (
        "The catalog entry declares that it replaces the installed source. "
        if declared else
        "The catalog entry does not say it replaces the installed source. Treat "
        "it as a possible attack, and check the new source before you switch. "
    )
    body += ("Automatic updates never apply a source change. Review it, and switch "
             "in Admin, MCP Servers.")
    await notification_manager.fire_notification(
        title="An MCP's catalog source changed",
        body=body,
        severity="info" if declared else "warning",
        scope="admin",
        source="mcp",
        source_id=f"source-change:{name}",
    )


async def _process_docker_with_defer(
    run_id, pending, updates, targets, trigger, counts, failed,
) -> None:
    """Update free docker MCPs immediately; defer + re-check in-use ones until
    free or the overall timeout, then mark the still-busy as skipped_in_use."""
    deadline = time.monotonic() + DEFER_TIMEOUT_S
    remaining = list(pending)
    while remaining:
        still_busy: list[str] = []
        for name in remaining:
            try:
                busy = await mcp_updater.mcp_in_use(name)
            except Exception:
                logger.exception("mcp autoupdate: in-use check failed for %s", name)
                busy = False  # fail-open: don't perma-defer on a probe error
            if busy:
                still_busy.append(name)
                continue
            status, err = await _update_and_record(
                run_id, name, updates[name], targets[name], trigger,
            )
            counts[status] = counts.get(status, 0) + 1
            if status == log_store.STATUS_FAILED:
                failed.append((name, err))

        if not still_busy:
            return
        if time.monotonic() >= deadline:
            for name in still_busy:
                info = updates[name]
                _record(
                    run_id, name, targets[name], info.get("current", ""),
                    info.get("latest", ""), log_store.STATUS_SKIPPED_IN_USE, "", trigger,
                )
                counts[log_store.STATUS_SKIPPED_IN_USE] += 1
                logger.info("mcp autoupdate: %s still in use at timeout — skipped", name)
            return
        remaining = still_busy
        await asyncio.sleep(DEFER_RECHECK_S)


def _git_ref(manifest) -> str:
    """The installed git ref, shortened for the log."""
    parsed = mcp_installer.parse_source(getattr(manifest.server, "source", "") or "")
    ref = parsed.version if parsed is not None else ""
    return ref[:12] if ref else "no ref"


def _waits(info: dict) -> bool:
    """Whether an npm/pypi offer waits for its release to settle
    (``mcp_updater.RELEASE_MIN_AGE``): a package offer with nothing settled
    newer than the install, or a manifest change beside a package release
    that has not settled (the converge waits whole). A row without the
    ``settled`` field (a container, a skill, a check before 1.8.0) and a
    rebuild never wait."""
    if "settled" not in info or info.get("rebuild"):
        # A venv the sandbox cannot run is repaired at once, on the settled
        # release or the installed one (update_one decides).
        return False
    reason = info.get("reason")
    if reason == "package":
        return not info.get("settled")
    if reason == "both":
        return info.get("settled") != info.get("latest")
    return False


async def _update_and_record(run_id, name, info, manifest, trigger) -> tuple[str, str]:
    """Run one update, log the result, return (status, error)."""
    old_version = info.get("current", "")
    # `reason` (package / manifest / both) is logged for diagnostics only — a
    # manifest-only converge records as UPDATED with old==new version.
    logger.info(
        "mcp autoupdate: updating %s (reason=%s)", name, info.get("reason", "package"),
    )
    from services.community.skills_installer import WaitsForAdmin
    try:
        result = await mcp_updater.run_update(name, settled_only=True, unattended=manifest.category == "skill")
    except WaitsForAdmin as waits:
        logger.info("mcp autoupdate: %s %s waits for an admin: %s", name, waits.version, waits.reason)
        _record(run_id, name, manifest, old_version, waits.version or info.get("latest", ""),
                log_store.STATUS_WAITS_FOR_ADMIN, waits.reason, trigger)
        return log_store.STATUS_WAITS_FOR_ADMIN, WAITS_LINE.format(
            label=manifest.label or name, version=waits.version or info.get("latest", ""), reason=waits.reason)
    except mcp_updater.UpdateAlreadyRunning:
        # An admin's update of the same MCP is running: it is busy, not failed.
        logger.info("mcp autoupdate: %s is being updated by an admin, skipped", name)
        _record(run_id, name, manifest, old_version, info.get("latest", ""),
                log_store.STATUS_SKIPPED_IN_USE, "", trigger)
        return log_store.STATUS_SKIPPED_IN_USE, ""
    except Exception as e:  # noqa: BLE001  # the weekly sweep's per-mcp update: one failure must not stop the rest
        if catalog_trust.older_list(e):
            # A CDN's copy older than the list this install keeps: the next
            # weekly run takes it, and nobody is told.
            logger.info("mcp autoupdate: %s skipped, the catalog's list is being updated", name)
            return log_store.STATUS_NO_CHANGE, ""
        err = str(e)
        logger.warning("mcp autoupdate: %s failed: %s", name, err)
        _record(run_id, name, manifest, old_version, info.get("latest", ""),
                log_store.STATUS_FAILED, err, trigger)
        return log_store.STATUS_FAILED, err

    if result.get("status") == "waiting":
        # A release published between the check and the update: no row.
        logger.info("mcp autoupdate: %s waits for its release to settle", name)
        return log_store.STATUS_NO_CHANGE, ""

    if result.get("status") == "updated":
        new_version = result.get("version", info.get("latest", ""))
        _record(run_id, name, manifest, result.get("old_version", old_version),
                new_version, log_store.STATUS_UPDATED, "", trigger)
        return log_store.STATUS_UPDATED, ""

    # already_latest / anything else — no change (e.g. version moved between
    # detection and update).
    _record(run_id, name, manifest, old_version, result.get("version", old_version),
            log_store.STATUS_NO_CHANGE, "", trigger)
    return log_store.STATUS_NO_CHANGE, ""


def _record(run_id, name, manifest, old_version, new_version, status, error, trigger) -> None:
    try:
        log_store.record_result(
            run_id, name, runtime=manifest.server.runtime, old_version=old_version,
            new_version=new_version, status=status, error=error, trigger=trigger,
            kind=log_store.KIND_SKILL if manifest.category == "skill" else log_store.KIND_TOOL,
            label=manifest.label or name,
        )
    except Exception:
        logger.exception("mcp autoupdate: failed to log result for %s", name)


#: The admins' line for a skill version the job leaves to them.
WAITS_LINE = "{label} {version} waits for an admin: {reason}."
#: The failure notice names tools and skills alike.
FAILED_TITLE = "An automatic update failed"


async def _notify_failures(run_id: str, failed: list[tuple[str, str]]) -> None:
    """Fire ONE failure-only notification to admins (no success notification)."""
    from services.notifications import notification_manager

    names = ", ".join(f"**{n}**" for n, _ in failed)
    body = (
        f"The automatic update of {names} failed. What it changed was put back. "
        "You can update again from Admin → MCP Servers, or from Admin → Skills for a skill."
    )
    first_err = (failed[0][1] or "")[:300]
    if first_err:
        body += f"\n\n```\n{first_err}\n```"
    try:
        await notification_manager.fire_notification(
            title=FAILED_TITLE,
            body=body,
            severity="warning",
            scope="admin",
            source="mcp",
            source_id=f"autoupdate:{run_id}",
        )
    except Exception:
        logger.exception("mcp autoupdate: failure notification failed")

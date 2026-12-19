"""The boot's background jobs: the table, in the order the boot reaches each,
the step that starts each phase's jobs, and the stop of the jobs that end
before the sessions close.

Each boot step starts its phase as its last statement (``startup``), so a job
starts after every registration of its step and before the first request. A
row's ``when`` is the one place an install-kind condition lives; a job that
reads the store for its condition keeps it inside, in its thread. Every job
runs under the owner ``boot`` and is cancelled at once at the stop (a loop
never ends by itself), the rows marked ``stops_first`` before the sessions
close (``startup_shutdown._stop_workers``)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from core import background

logger = logging.getLogger("otodock")

OWNER = "boot"
REGISTRATIONS, MCPS, SERVICES = "registrations", "mcps", "services"


def _always() -> str:
    return ""


@dataclass(frozen=True)
class BootJob:
    name: str
    phase: str
    start: Callable[[], Coroutine[Any, Any, Any]]
    # "" to start, else the sentence the boot logs for not starting it.
    when: Callable[[], str] = _always
    stops_first: bool = False
    # Run right after the job's own stop, before the next one stops.
    after_stop: Callable[[], Awaitable[None]] | None = None


# --- The bodies the table runs that are the boot's own -----------------------

async def _move_histories() -> None:
    """The histories an earlier release kept inside the tracked folders move
    into the proxy's own data; a folder's first use moves its own first
    (``services/infra/history_move.py``)."""
    from services.infra import history_move
    await asyncio.to_thread(history_move.run_pass)


async def _prime_delete_watch() -> None:
    from services.infra import file_bookkeeping
    await asyncio.to_thread(file_bookkeeping.prime_session_delete_watch)


# Docker MCP bring-up runs in the BACKGROUND: on a fresh box it pulls
# multi-GB images (file-tools → Collabora), and doing that synchronously
# here blocked the HTTP bind for minutes with the service reading as
# `active` but unbound — indistinguishable from a hang. Sessions that
# start before a container is up get connect-refused tool errors until it
# is (same behavior as a boot where docker was unavailable); the pull
# progress itself is logged by docker_manager.
async def _docker_mcp_bringup(docker_manager: ModuleType | None = None) -> None:
    """The docker MCPs brought up off the loop, a failure logged. The server
    sessions the tools' door held before this start are lost (their
    sessions' next calls say so)."""
    from services.containers import door
    manager = docker_manager if docker_manager is not None else _import("services.mcp.docker_manager")
    door.load_held()
    try:
        await asyncio.to_thread(manager.startup_docker_mcps)
    except Exception:
        logger.exception("Docker MCP bring-up failed (non-fatal)")
    from services.containers import platform_service
    try:
        await asyncio.to_thread(platform_service.prepare_on_bare_metal)
    except Exception:
        logger.exception("The platform services' bring-up failed (non-fatal)")


# The language identifier (dictation's Automatic pick): the 22 MB model
# (about 100 MB resident) loads once per process, off the loop, ahead of
# the first socket (one that lands first loads it itself, off the loop),
# and only where a chat STT provider exists.
def _prewarm_language_identifier_now() -> None:
    from services.media import audio_service
    if audio_service.language_identify_prewarm_wanted():
        from audio.providers.lid.ecapa import prewarm_language_identifier
        prewarm_language_identifier(None, audio_service.language_identify_threads())


async def _prewarm_language_identifier() -> None:
    await asyncio.to_thread(_prewarm_language_identifier_now)


# What the last process left, once the boot settles, in this order: the
# messages that waited in a chat's queue are armed, the turns it cut are
# continued (``continue_pass``), the reloads and moves that waited are
# settled, the runs that never started start, the wakes parked on chats are
# redelivered (delayed so satellites get their reconnect window first: a
# wake whose machine is still offline just re-persists and that machine's
# own reconnect pass retries it), and what came due in the downtime fires.
# The order is the rule: a wake or a fire must not start a session on a chat
# whose cut turn the pass has not reached.
_BOOT_SETTLE_S = 10.0
_BOOT_WAKES_AFTER_S = 15.0


async def _end_start_hold() -> None:
    """Wait for a compute machine the reloaded sessions run on
    (``compute_bootstrap.await_back``, bounded), then end the start's hold.
    The continue's steps run after this, so what a door held goes out in the
    boot's order."""
    from core import drain
    from services.remote import compute_bootstrap
    if not drain.starting():
        return
    try:
        await compute_bootstrap.await_back()
    except BaseException:
        drain.drop_start_hold()
        raise
    await drain.end_start_hold()


async def _boot_continue() -> None:
    from api.auth import admin_users
    from api.remote import machine_update
    from services.apps import link_upgrade
    from services.community import skill_bound
    from services.infra import credential_key_notice, search_accents
    from services.mcp import mcp_venv_bootstrap, tool_listing
    from services.phone import outside_upgrade, wrapup
    from services.scheduler import continue_pass, run_end, run_recovery, scheduler
    await asyncio.sleep(_BOOT_SETTLE_S)
    await _end_start_hold()
    steps = (
        ("the queued messages", continue_pass.arm_queues),
        ("the continue pass", continue_pass.run_pending),
        ("the runs not taken up again", run_recovery.report_failed_at_boot),
        ("the reports owed", run_end.send_owed),
        ("the waiting reloads and moves", continue_pass.settle_waiters),
        ("the runs that never started", run_recovery.start_pending_runs),
        ("the task rows left behind", scheduler.remove_leftovers),
        ("the outside callers of the update", outside_upgrade.first_boot),
        ("the earlier calls of the update", outside_upgrade.name_old_calls),
        ("the conversations tool of the update", outside_upgrade.add_conversations_tool),
        ("the shared links of the update", link_upgrade.first_boot),
        ("the wrap-ups left open", wrapup.resume_after_boot),
        ("the bundled tools of the update", tool_listing.relist_bundled_after_upgrade),
        ("the tools left out of sessions", mcp_venv_bootstrap.tell_admins),
        ("the long guides the bound changed", skill_bound.tell_admins),
        ("the search that cannot ignore accents", search_accents.tell_admins),
        ("the key to the stored secrets", credential_key_notice.tell_admins),
        ("the accounts that share an email", admin_users.tell_admins_of_email_pairs),
        ("the computers below the floor", machine_update.tell_below_floor),
    )
    for name, step in steps:
        try:
            done = await step()
            if done:
                logger.info("Startup, %s: %s", name, done)
        except Exception:
            logger.exception("Startup, %s: failed (continuing)", name)
    await asyncio.sleep(max(0.0, _BOOT_WAKES_AFTER_S - _BOOT_SETTLE_S))
    try:
        held = await scheduler.fire_held()
        if held:
            logger.info("Startup: fired %d continuation(s) held while the platform started", held)
    except Exception:
        logger.exception("Startup: the held continuations failed")
    try:
        woken = await scheduler.redeliver_pending_wakes()
        if woken:
            logger.info("Startup wake redelivery: woke %d chat(s)", woken)
    except Exception:
        logger.exception("Startup wake redelivery sweep failed")
    try:
        fired = await scheduler.fire_downtime()
        if fired:
            logger.info("Startup: fired %d task(s) that came due while the platform was down",
                        fired)
    except Exception:
        logger.exception("Startup: the downtime's fires failed")


async def _alive_beat() -> None:
    """Say the platform is alive (``platform_marks``), so the next boot
    knows since when it was down."""
    from services.infra import platform_marks
    while True:
        await asyncio.sleep(platform_marks.BEAT_S)
        try:
            await asyncio.to_thread(platform_marks.beat)
        except Exception:  # noqa: BLE001  # a database outage: the next beat tries again
            logger.debug("the alive beat failed", exc_info=True)


# One register per relay provider in use, once boot settles: an upgraded
# install sends its event kinds and signs, a mistaken switch-off is healed,
# and the unbinds left pending are sent.
async def _boot_relay_events() -> None:
    await asyncio.sleep(20)
    try:
        from services.webhooks import relay_events
        await relay_events.sync_all()
    except Exception:
        logger.exception("Startup relay events registration failed (non-fatal)")


# Hosted turn-classifier token refresh. When the Groq turn classifier runs
# through the hosted relay, the minted token baked into the pushed phone
# config expires server-side after 24h, and the proxy re-mints at most every
# 12h (in-process cache). Re-push the phone config every 6h so a long-lived
# phone daemon always holds a fresh, non-expired token. Cheap + gated: a
# no-op unless the hosted classifier is actually in use (an active relay Groq
# sub with no BYO key overriding it — base_url is empty otherwise), and with
# no phone daemon connected nothing is sent (the config is still assembled).
async def _phone_classifier_token_refresh_loop():
    from services.phone import phone_config
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            _, base_url = await phone_config.classifier_credentials()
            if base_url:
                await phone_config.notify_phone_config_changed()
        except Exception:
            logger.exception("phone classifier token refresh failed")


def _registry_sweep() -> Coroutine[Any, Any, None]:
    """The 60 s sweep over the registries the services step wired (their
    broadcasters are set before the step's last statement)."""
    from core.remote import install_registry, transfer_registry
    from core.session import warmup_registry
    from startup_sweeps import _registry_sweep_loop, _sweep_items
    return _registry_sweep_loop(_sweep_items(warmup_registry, install_registry, transfer_registry))


def _seeder_ready() -> str:
    from services.community import template_app_seeder
    return "" if template_app_seeder.queue_ready() else "Template app seeder not started (no queue)"


def _license_check_reason() -> str:
    from services.billing import license_check_worker
    return license_check_worker.not_started_reason()


def _release_check_reason() -> str:
    from services.infra import release_check
    return release_check.not_started_reason()


async def _wait_for_refreshes() -> None:
    from services.oauth import oauth_refresh_worker
    await oauth_refresh_worker.wait_for_refreshes()


def _import(name: str) -> ModuleType:
    import importlib
    return importlib.import_module(name)


BOOT_JOBS: tuple[BootJob, ...] = (
    BootJob("offboarding-sessions-reconcile", REGISTRATIONS,
            lambda: _import("services.agents.offboarding_sessions").reconcile_after_boot()),
    BootJob("offboarding-transfer-reconcile", REGISTRATIONS,
            lambda: _import("services.agents.offboarding_transfer").reconcile_after_boot()),
    BootJob("personal-only-accounts", REGISTRATIONS,
            lambda: _import("services.agents.offboarding_bindings").clear_personal_only_after_boot()),
    BootJob("history-move", REGISTRATIONS, _move_histories),
    BootJob("delete-watch-prime", REGISTRATIONS, _prime_delete_watch),
    BootJob("template-app-seeder", REGISTRATIONS,
            lambda: _import("services.community.template_app_seeder").drain(), when=_seeder_ready),
    BootJob("app-handlers-boot", REGISTRATIONS, lambda: _import("services.apps.app_handlers").boot()),
    BootJob("docker-bringup", MCPS, _docker_mcp_bringup),
    BootJob("audience-warmup", SERVICES, lambda: _import("services.notifications.audience").warm_up()),
    BootJob("direct-reaper", SERVICES,
            lambda: _import("core.layers.direct.session").reap_idle_direct_sessions()),
    BootJob("remote-reaper", SERVICES,
            lambda: _import("core.remote.remote_reaper").reap_idle_remote_sessions()),
    BootJob("gateway-push", SERVICES, lambda: _import("core.remote.mcp_gateway_push").run_push_loop()),
    BootJob("task-session-reaper", SERVICES,
            lambda: _import("core.session.session_state").reap_idle_task_sessions()),
    BootJob("interactive-reaper", SERVICES,
            lambda: _import("core.session.interactive_registry").reaper_loop()),
    BootJob("slot-reconciliation", SERVICES, lambda: _import("core.concurrency")._reconciliation_loop()),
    BootJob("concurrency-maintenance", SERVICES, lambda: _import("core.concurrency").maintenance_loop()),
    BootJob("prewarm-reaper", SERVICES, lambda: _import("core.session.prewarm_session_registry").reap_loop()),
    BootJob("language-identifier", SERVICES, _prewarm_language_identifier),
    BootJob("library-reconcile", SERVICES,
            lambda: _import("services.knowledge.library_projector").reconcile_loop()),
    BootJob("app-supervisor-sweep", SERVICES, lambda: _import("services.apps.app_supervisor").sweep_loop()),
    BootJob("satellite-heartbeat", SERVICES,
            lambda: _import("core.remote.satellite_connection").get_connection_manager().heartbeat_monitor()),
    BootJob("boot-continue", SERVICES, _boot_continue),
    BootJob("alive-beat", SERVICES, _alive_beat),
    BootJob("health-sample", SERVICES, lambda: _import("services.infra.health_parts").sample_loop()),
    BootJob("drain-activity", SERVICES, lambda: _import("startup_drain").activity_loop()),
    BootJob("relay-events", SERVICES, _boot_relay_events),
    BootJob("tunnel-sweeper", SERVICES,
            lambda: _import("core.remote.satellite_http_tunnel").get_dispatcher().sweep_leaked_streams()),
    BootJob("registry-sweep", SERVICES, _registry_sweep),
    BootJob("staging-sweep", SERVICES, lambda: _import("api.media.uploads").staging_sweep_loop()),
    BootJob("phone-classifier-token", SERVICES, _phone_classifier_token_refresh_loop),
    BootJob("oauth-refresh", SERVICES,
            lambda: _import("services.oauth.oauth_refresh_worker").refresh_loop(),
            stops_first=True, after_stop=_wait_for_refreshes),
    BootJob("subscription-renewer", SERVICES,
            lambda: _import("services.webhooks.subscription_renewer").renew_loop(), stops_first=True),
    BootJob("license-check", SERVICES,
            lambda: _import("services.billing.license_check_worker").check_loop(),
            when=_license_check_reason, stops_first=True),
    BootJob("release-check", SERVICES, lambda: _import("services.infra.release_check").check_loop(),
            when=_release_check_reason, stops_first=True),
    BootJob("phone-health", SERVICES,
            lambda: _import("services.phone.phone_health_worker").health_loop(), stops_first=True),
    BootJob("token-freshness", SERVICES,
            lambda: _import("services.engines.token_fanout").freshness_loop(), stops_first=True),
)


def start(phase: str) -> list[str]:
    """Start the phase's jobs, in table order: each that is not running
    already and whose ``when`` answers "". A row that raises is logged under
    its name and the next one starts. Returns the names started."""
    started: list[str] = []
    for row in BOOT_JOBS:
        if row.phase != phase:
            continue
        try:
            if background.live(OWNER, row.name) is not None:
                logger.warning("Startup: %s is running already; not started again", row.name)
                continue
            reason = row.when()
            if reason:
                logger.info("%s", reason)
                continue
            background.spawn(row.start(), name=row.name, owner=OWNER, at_stop=background.CANCEL)
            started.append(row.name)
        except Exception:
            logger.exception("Startup: %s did not start (continuing)", row.name)
    if started:
        logger.info("Startup, the %s step's background jobs: %s", phase, ", ".join(started))
    return started


async def stop_first(log: logging.Logger = logger) -> None:
    """The jobs that stop before the sessions close, in table order, a
    failure logged and the next still stopped."""
    for row in BOOT_JOBS:
        if not row.stops_first:
            continue
        try:
            if await background.stop(OWNER, row.name):
                log.info("%s stopped", row.name)
            if row.after_stop is not None:
                await row.after_stop()
        except Exception:
            log.exception("%s stop failed (continuing)", row.name)

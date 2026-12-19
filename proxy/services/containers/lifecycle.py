"""A Docker tool's container put to sleep and woken, under its tool's lock
(``state.locked``): the two compose runs the door and the idle sweep ask for,
and the admin's new memory limit given to it while it runs.

A wake brings up only the tool's own service from the image already on this
host (no pull, no build: an update fetches images), applying a ``.env`` saved
while it slept; a compose config that changed meanwhile makes every service
of the tool again. A sleep stops only the tool's own
service, so a sidecar (the file tools' Collabora) never stops, and the
container, its writable layer and its logs stay. Blocking: the callers run
them in a thread.
"""

from __future__ import annotations

import json
import logging
import subprocess

import config
from core.config import deployment
from services.containers import state
from services.mcp import docker_manager, mcp_manifest_types as _mt

logger = logging.getLogger("otodock.containers")

_SLEEP_TIMEOUT_S = 60
_WAKE_TIMEOUT_S = 120


def managed(manifest) -> bool:
    """Whether the platform drives this tool's container: every Docker tool
    but one an install in Docker runs as a platform service (no image of its
    own: the file tools there)."""
    if not _mt.is_container(getattr(manifest, "server", None)):
        return False
    return not (deployment.in_docker_compose() and not (getattr(manifest.server, "image", "") or ""))


def kept_running(name: str, keep_running: set[str] | None = None) -> bool:
    """An admin keeps the tool running (Keep running). Never on a hosted
    install, whatever is stored: every tool sleeps there."""
    if config.OTODOCK_CLOUD:
        return False
    if keep_running is None:
        from storage.mcp import mcp_store
        keep_running = mcp_store.get_keep_running()
    return name in keep_running


def runs_with_platform(manifest) -> bool:
    """One of the platform's own tools that runs while the platform runs
    (``server.starts: "with_platform"``; the manifest reader lowers that word
    for every other package)."""
    from services.mcp.mcp_manifest_blocks import STARTS_WITH_PLATFORM
    return getattr(manifest.server, "starts", "") == STARTS_WITH_PLATFORM


def stays_warm(manifest, keep_running: set[str] | None = None) -> bool:
    """A container that never sleeps: one of the platform's own tools that
    runs with it, a tool an admin keeps running, or one the platform does
    not drive."""
    if not managed(manifest) or runs_with_platform(manifest):
        return True
    return kept_running(manifest.name, keep_running)


def starts_at_boot(manifest) -> bool:
    """A boot starts a tool that stays warm, and one with no record of its
    tools for its container as it is (its first session reads it); every other
    sleeps until its first use."""
    from services.mcp import tool_listing
    if stays_warm(manifest):
        return True
    key = str(getattr(manifest, "server_name", "") or manifest.name)
    return tool_listing.saved_platform(key, tool_listing.container_fingerprint(manifest)) is None


def wake_service(svc, budget_s: float) -> bool:
    """Start a platform service's container, found by its labels, once
    its last run has exited (a run that does not end in
    ``door.SERVICE_EXIT_WAIT_S`` is stopped: no job holds it, its caller
    holds the job's slot). False when it did not start, why in the state."""
    from services.containers import door, platform_service
    with state.of(svc.name).lock:
        cid, why = platform_service.container_of(svc)
        if not cid:
            state.failed_start(svc.name, why)
            return False
        if platform_service.running(cid) and not platform_service.wait_exit(
                cid, min(door.SERVICE_EXIT_WAIT_S, budget_s)):
            platform_service.stop(cid)
        error = platform_service.start(cid, budget_s)
        if error:
            state.failed_start(svc.name, error)
            return False
        return True


def sleep_service(svc) -> bool:
    """Stop a platform service's container when it runs. False when it
    was not running or could not be stopped."""
    from services.containers import platform_service
    with state.of(svc.name).lock:
        cid, _why = platform_service.container_of(svc)
        if not cid or not platform_service.running(cid):
            return False
        if not platform_service.stop(cid):
            logger.warning("Platform service %s: not stopped", svc.name)
            return False
    logger.info("Platform service %s: stopped, no job used it", svc.name)
    return True


@state.locked
def wake_container(manifest) -> bool:
    """Bring the tool's own service up. False when it did not start: why is
    the state's (``state.failed_start``, written here and by compose's own
    run)."""
    service = docker_manager._target_service(manifest)
    if service is None:
        state.failed_start(manifest.name, "Its own service cannot be named in its compose file.")
        return False
    try:
        env_changed = docker_manager._inject_mcp_env(manifest)
        # The drift check refreshes the tool's compose form itself.
        drifted = docker_manager._compose_drifted(manifest)
    except ValueError as e:
        state.failed_start(manifest.name, str(e))
        return False
    # Made again: every service of the tool when its compose file changed
    # while it slept (its network, its helpers' settings), its own service
    # alone when only its ``.env`` did.
    again = ["--force-recreate"] if drifted else ["--force-recreate", service] if env_changed else [service]
    return docker_manager._compose_up(manifest, ["up", "-d", "--no-build", "--pull", "never", *again],
                                      timeout=_WAKE_TIMEOUT_S, t1_retry=True)



def tool_estimate_mb(manifest) -> int:
    """What a start of the tool's container is counted as on the platform's
    host: its memory limit as the rewrite applies it, at most one HEAVY
    session. Reads the database and its files: run it in a thread."""
    from services.mcp import compose_rewrite
    return min(compose_rewrite.effective_memory_mb(manifest), config.SESSION_EST_HEAVY_MB)

@state.locked
def sleep_container(manifest) -> bool:
    """Stop the tool's own service. False when it cannot be named (a sidecar
    is never stopped in its place) or compose failed."""
    service = docker_manager._target_service(manifest)
    if service is None:
        logger.warning("Docker MCP %s: not put to sleep, its own service cannot be named", manifest.name)
        return False
    try:
        result = subprocess.run(
            docker_manager._compose_cmd(manifest, "stop", service),
            capture_output=True, text=True, timeout=_SLEEP_TIMEOUT_S,
            cwd=str(manifest.mcp_dir), env=docker_manager._compose_env(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("Docker MCP %s: not put to sleep: %s", manifest.name, e)
        return False
    if result.returncode != 0:
        logger.warning("Docker MCP %s: not put to sleep: %s", manifest.name, result.stderr[:300])
        return False
    # Asleep, by the sweep or an admin's Stop: whatever it said it was
    # working on ended with it.
    state.of(manifest.name).held_since = 0.0
    logger.info("Docker MCP %s: asleep until its next use", manifest.name)
    return True


#: What ``update_memory`` did: the running container has the limit now; no
#: container of the tool runs, so its next start takes the form; the form
#: names no limit, which Docker cannot take off a running container, so the
#: limit goes when the tool starts again.
MEMORY_NOW, MEMORY_AT_START, MEMORY_AT_RESTART = "now", "at its start", "when it starts again"
MEMORY_DONE = frozenset({MEMORY_NOW, MEMORY_AT_START, MEMORY_AT_RESTART})


@state.locked
def update_memory(manifest) -> str:
    """The memory limit the tool's compose form names, given at once to its
    own service's running container: ``docker update`` changes a running
    container's limit with no restart. The form is written first. On bare
    metal its hash is then recorded when the container was made from the form
    before it, so no later start makes it again for this alone. Returns a word
    of ``MEMORY_DONE``, or why Docker refused."""
    pre = docker_manager._compose_config_hash(manifest)
    recorded = docker_manager._read_recorded_compose_hash(manifest)
    try:
        docker_manager.refresh_compose_form(manifest)
    except (OSError, ValueError) as e:
        return str(e)
    service = docker_manager._target_service(manifest)
    if service is None:
        return MEMORY_AT_RESTART
    env = docker_manager._compose_env()
    try:
        running = subprocess.run(docker_manager._compose_cmd(manifest, "ps", "-q", service), capture_output=True,
                                 text=True, timeout=15, env=env)
        if running.returncode != 0:
            return running.stderr.strip()[-300:] or "Docker did not answer."
        ids = running.stdout.split()
        if not ids:
            return MEMORY_AT_START
        form = subprocess.run(docker_manager._compose_cmd(manifest, "config", "--format", "json"),
                              capture_output=True, text=True, timeout=30, env=env)
        if form.returncode != 0:
            return form.stderr.strip()[-300:] or "Docker did not read the tool's compose file."
        svc = (json.loads(form.stdout).get("services") or {}).get(service) or {}
        limits = ((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}
        memory = int(svc.get("mem_limit") or limits.get("memory") or 0)
        if memory <= 0:
            return MEMORY_AT_RESTART
        # Unset, Docker gives a container as much swap as memory.
        swap = int(svc.get("memswap_limit") or 2 * memory)
        args = ["--memory", str(memory), "--memory-swap", str(swap)]
        if svc.get("mem_reservation"):
            args += ["--memory-reservation", str(int(svc["mem_reservation"]))]
        done = subprocess.run(["docker", "update", *args, *ids], capture_output=True, text=True, timeout=30,
                              env=env)
    except subprocess.TimeoutExpired:
        return "Docker did not answer in time."
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError) as e:
        return str(e) or type(e).__name__
    if done.returncode != 0:
        return done.stderr.strip()[-300:] or f"docker update ended with {done.returncode}."
    if recorded is not None and recorded == pre:
        docker_manager._record_compose_hash(manifest)
    logger.info("Docker MCP %s: memory limit now %d bytes", manifest.name, memory)
    return MEMORY_NOW

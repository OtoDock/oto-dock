"""The platform's own containers that are no tool: one record each, which
the door wakes (``door.ready``), ``lifecycle`` starts and stops, and the idle
sweep puts to sleep. A platform service is never an MCP: it is not in the
registry, no agent is given it, and no tool list shows it.

Its container has no fixed name: it is the one whose compose project is the
stack's own and whose service is the record's, read from Docker's labels
(``upgrade.sh``'s ``platform_container`` rule). More than one is refused, so
two stacks on one Docker never touch each other's container. Docker is asked
nothing the socket proxy does not already allow: list, inspect, wait, start
and stop of containers (and, for ``tool_network``, the tools' networks).
Blocking: the callers run it in a thread.
"""

from __future__ import annotations

import json
import logging
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import config
from core.config import deployment

logger = logging.getLogger("otodock.containers")

_DOCKER_TIMEOUT_S = 30
_PROJECT_LABEL = "com.docker.compose.project"
_SERVICE_LABEL = "com.docker.compose.service"


@dataclass(frozen=True)
class PlatformService:
    """One platform service: ``name`` its state's key and the name no tool
    may take (``compose_rewrite._PLATFORM_SERVICES``), ``service`` its
    compose service, ``folder`` its bare-metal folder at the repository's
    root, ``port`` and ``health`` where it answers, ``mem_limit`` its
    compose file's memory limit as written there (``estimate_mb``)."""

    name: str
    service: str
    folder: str
    port: int
    health: str = "/health"
    label: str = ""
    mem_limit: str = ""


#: The browser that draws an app's pictures (``render-browser/``). Port 8941:
#: 8931 to 8934 are taken by the platform's tools.
RENDER = PlatformService("render-browser", "render-browser", "render-browser", 8941,
                         label="render browser", mem_limit="${OTODOCK_RENDER_MEM_LIMIT:-1g}")
SERVICES: tuple[PlatformService, ...] = (RENDER,)

_own_project: str | None = None


def estimate_mb(svc: PlatformService) -> int:
    """What a start of the service is counted as on the platform's host: its
    compose limit as compose resolves it, at most one HEAVY session."""
    from services.mcp import compose_rewrite
    size = compose_rewrite.size_bytes(svc.mem_limit) or 0
    return min(size // (1024 * 1024) or config.SESSION_EST_HEAVY_MB, config.SESSION_EST_HEAVY_MB)


def base_url(svc: PlatformService) -> str:
    """Where the proxy reaches it: its service name on the stack's network
    (T2), the loopback port its folder's compose file publishes (T1)."""
    return f"http://{deployment.platform_service_host(svc.service)}:{svc.port}"


def _docker(*args: str, timeout: float = _DOCKER_TIMEOUT_S) -> subprocess.CompletedProcess:
    from services.mcp import docker_manager
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout,
                          env=docker_manager._compose_env())


# What the read of the proxy's own container asks Docker: its id, its host
# name and its labels, as one JSON object.
_OWN_FORMAT = '{"id":{{json .Id}},"hostname":{{json .Config.Hostname}},"labels":{{json .Config.Labels}}}'


def _read_own() -> tuple[str, dict] | None:
    """The proxy's own container on a Docker install, read by its host name:
    ``(its id, its labels)``; ``("", {})`` when Docker answers that no
    container carries that name, or the container that does has another
    host name (a ``hostname:`` override); None when Docker did not answer.
    Asked for a container alone: an inspect of no type goes on to the
    daemon's info and plugins, which the socket proxy refuses, so a name
    that is no container would read as no answer."""
    host = socket.gethostname()
    try:
        r = _docker("container", "inspect", "--format", _OWN_FORMAT, host)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return ("", {}) if "no such container" in (r.stderr or "").lower() else None
    try:
        found = json.loads(r.stdout)
    except ValueError:
        return None
    if not isinstance(found, dict) or not found.get("id") or found.get("hostname") != host:
        return "", {}
    return str(found["id"]), dict(found.get("labels") or {})


def project(svc: PlatformService) -> str:
    """The compose project its container belongs to: on T2 the project of
    the proxy's own container (its labels, read once), "" when they cannot
    be read; on T1 the folder's own, ``otodock-<install>-<name>``."""
    global _own_project
    if not deployment.in_docker_compose():
        return f"otodock-{config.INSTALL_ID}-{svc.name}".lower()
    if _own_project is None:
        found = str(((_read_own() or ("", {}))[1]).get(_PROJECT_LABEL) or "")
        if not found:
            logger.warning("The proxy's own compose project cannot be read; %s is not used", svc.name)
            return ""
        _own_project = found
    return _own_project


def own_container() -> str | None:
    """The proxy's own container's id on a Docker install (``_read_own``):
    "" when Docker answers that no container is the proxy's, None when
    Docker did not answer. Not kept here: ``tool_network`` keeps the
    answer."""
    found = _read_own()
    return None if found is None else found[0]


def container_of(svc: PlatformService) -> tuple[str, str]:
    """``(its container's id, "")``, or ``("", why)`` when there is none or
    more than one."""
    proj = project(svc)
    if not proj:
        return "", "the platform's own compose project cannot be read"
    try:
        r = _docker("ps", "-a", "--filter", f"label={_PROJECT_LABEL}={proj}",
                    "--filter", f"label={_SERVICE_LABEL}={svc.service}", "--format", "{{.ID}}")
    except (OSError, subprocess.SubprocessError) as e:
        return "", f"Docker did not answer: {e}"
    if r.returncode != 0:
        return "", (r.stderr or "Docker refused the list").strip()[-300:]
    ids = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    if not ids:
        return "", f"no container of {svc.service} in the project {proj}"
    if len(ids) > 1:
        return "", f"more than one container is {svc.service} in the project {proj}: {' '.join(ids)}"
    return ids[0], ""


def running(container: str) -> bool:
    try:
        r = _docker("inspect", "--format", "{{.State.Running}}", container)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and r.stdout.strip() == "true"


def wait_exit(container: str, timeout_s: float) -> bool:
    """Whether its last run has exited within ``timeout_s``."""
    try:
        r = _docker("wait", container, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return False
    except (OSError, subprocess.SubprocessError):
        return not running(container)
    return r.returncode == 0


def start(container: str, timeout_s: float) -> str:
    """``docker start``: "" when it worked, else Docker's words."""
    try:
        r = _docker("start", container, timeout=timeout_s)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e) or type(e).__name__
    return "" if r.returncode == 0 else (r.stderr or "docker start failed").strip()[-2000:]


def stop(container: str, timeout_s: float = 10) -> bool:
    try:
        r = _docker("stop", "-t", "5", container, timeout=timeout_s + 5)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


@dataclass(frozen=True)
class Folder:
    """A platform service's folder on a bare-metal install, in the shape
    ``docker_manager``'s compose helpers take a tool in: ``name``,
    ``mcp_dir``, ``server.docker_compose``, and its own ``project``."""

    name: str
    mcp_dir: Path
    server: SimpleNamespace
    project: str


def folder_of(svc: PlatformService) -> Folder | None:
    """Its folder at the checkout's root, None when there is none."""
    root = Path(config.BASE_DIR).parent / svc.folder
    if not (root / "docker-compose.yml").is_file():
        return None
    return Folder(svc.name, root, SimpleNamespace(docker_compose="docker-compose.yml", image=""), project(svc))


def prepare_on_bare_metal() -> None:
    """At a bare-metal proxy's start, in the background (the start never
    waits for it): each service's folder override written (the proxy's
    address it is told, its network pinned from the tools' pool), its image
    built when its folder changed (``docker_manager.build_folder``) and
    its container made stopped (``up --no-start``), so a job starts it. A
    build that fails is logged, and every check goes on unrendered."""
    if deployment.in_docker_compose():
        return
    from services.containers import state
    from services.mcp import compose_rewrite, docker_manager
    for svc in SERVICES:
        folder = folder_of(svc)
        if folder is None:
            continue
        compose_rewrite.ensure_t1_project_override(folder.project, svc.service,
                                                   folder.mcp_dir / "docker-compose.override.yml")
        if not docker_manager.build_folder(folder, ["up", "--no-start"]):
            state.failed_start(svc.name, "Its image could not be built on this host.")


def reset_for_tests() -> None:
    global _own_project
    _own_project = None

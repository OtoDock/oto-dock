"""Each Docker tool's own network on an install that runs in Docker.

A tool and its helper containers sit on a network of their own, which the
platform makes before the tool starts (``ensure``), joins with its own
container under its service name, and removes with the tool (``remove``).
The platform's server is the only other member: a tool reaches neither
another tool nor the platform's other services. Every network carries this
install's label (``INSTALL_LABEL``) and the tool's (``TOOL_LABEL``), and the
platform never joins, changes or removes a network of another install.

Which container is the platform's own is Docker's answer, read once per
process (``platform_service.own_container``), and it decides the shape the
compose rewrite writes (``network_for``):

- Docker names the container: every tool gets its own network.
- Docker answers that no container carries the host name, or the one that
  does carries another host name (a ``hostname:`` override): the tools stay
  on the install's one shared network, and the admins are told once
  (``SHARED_NOTICE``).
- Docker does not answer: nothing is decided (``NotAnswered``). No file
  changes and no tool moves; the start that asked fails as any Docker
  failure does, and the next one asks again.

A Docker tool the platform does not drive (one with no image of its own:
``lifecycle.managed``) stays on the shared network too.

At the boot (``boot``) the platform joins its networks before the door
dials a tool (``joined``), then moves every tool whose compose file changed
since its containers were made (``move``). A join the boot could not make
is made at the next start that finds the platform's container (``ensure``).
On bare metal nothing here runs: each tool already has a network of its own
there (``compose_rewrite``'s override). Blocking: the callers run it in a
thread.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import threading

import config
from core.config import deployment

logger = logging.getLogger("otodock.containers")

INSTALL_LABEL = "io.otodock.install"
TOOL_LABEL = "io.otodock.tool"
SHARED_NOTICE = "Your Docker tools share one network. OtoDock could not give each tool its own."
#: The admins' notice of a running tool the boot did not move.
REFUSED_NOTICE = "The {tool} tool still runs as before. It will not start again until this is fixed: {why}"
#: The admins' notice of a tool the boot stopped for a name it answers to.
STOPPED_NOTICE = "The {tool} tool was stopped. It will not start again until this is fixed: {why}"
#: The platform setting that keeps ``SHARED_NOTICE`` told once.
_TOLD = "tool_networks_shared_told"
#: How long a call waits at the boot for the platform to join its networks.
JOIN_WAIT_S = 30.0

_UNASKED = object()
# The platform's own container: its id, "" when Docker answered that the host
# name is no container, ``_UNASKED`` before an answer.
_own: object = _UNASKED
_lock = threading.Lock()
_joined = threading.Event()
# The boot's join of this install's networks did not end: the next start
# that finds the platform's container makes it.
_join_owed = False


class NotAnswered(ValueError):
    """Docker did not say which container is the platform's own."""

    def __init__(self) -> None:
        super().__init__("Docker did not answer which container is the platform's own. The next start asks again.")


class NetworkFailed(ValueError):
    """The tool's network could not be made or joined: the start fails."""


def _docker(*args: str):
    from services.containers import platform_service
    return platform_service._docker(*args)


def own_container() -> str:
    """The platform's own container's id, "" when Docker answered that it has
    none (the shared network then, told once). Raises ``NotAnswered``."""
    global _own
    with _lock:
        if isinstance(_own, str):
            return _own
        from services.containers import platform_service
        found = platform_service.own_container()
        if found is None:
            raise NotAnswered()
        _own = found
    _remember_told(bool(found))
    return found


def _remember_told(own: bool) -> None:
    """The admins told once that the tools share one network, and told again
    only after a start that found the platform's container."""
    from storage import database as task_store
    try:
        told = task_store.get_platform_setting(_TOLD) == "1"
        if own or told:
            if own and told:
                task_store.set_platform_setting(_TOLD, "")
            return
        task_store.set_platform_setting(_TOLD, "1")
    except Exception:  # noqa: BLE001  # a notice is never worth a tool's start
        logger.warning("The tools' shared network: its notice was not recorded", exc_info=True)
        return
    logger.warning(SHARED_NOTICE)
    from services.notifications import notification_manager
    notification_manager.fire_from_thread(
        title="Docker tools share one network", body=SHARED_NOTICE, severity="warning",
        scope="admin", source="platform", source_id="tool-networks/shared")


def shared_notice() -> str:
    """The admins' standing sentence while the tools share one network:
    ``SHARED_NOTICE`` once Docker answered that the platform has no container
    of its own; '' when each tool has a network of its own, before Docker
    answered, and on bare metal, where nothing here asks. Reads memory only."""
    return SHARED_NOTICE if _own == "" else ""


def shares_network() -> bool:
    """Whether a tool may still answer on the install's shared network: Docker
    answered that the platform has no container of its own, or nothing has
    asked yet (a tool that runs has not moved). Reads memory only."""
    return not (isinstance(_own, str) and _own)


def name_of(manifest) -> str:
    """The tool's own network: ``otodock-<install id>-tool-<name>``."""
    from services.mcp import compose_rewrite
    return f"otodock-{config.INSTALL_ID}-tool-{compose_rewrite._slug(manifest.name)}".lower()


def network_for(manifest) -> str:
    """The network the compose rewrite puts every service of the tool on: a
    tool the platform does not drive stays on the shared one. Raises
    ``NotAnswered``."""
    from services.containers import lifecycle
    return name_of(manifest) if lifecycle.managed(manifest) and own_container() else config.OTODOCK_NETWORK


def _inspect(network: str) -> dict | None:
    """A network as Docker describes it; None when there is none. Raises
    ``NetworkFailed`` when Docker does not answer."""
    try:
        r = _docker("network", "inspect", network)
    except (OSError, subprocess.SubprocessError) as e:
        raise NetworkFailed(f"Docker did not answer about the network {network}: {e}") from e
    if r.returncode != 0:
        if "not found" in (r.stderr or "").lower() or "no such" in (r.stderr or "").lower():
            return None
        raise NetworkFailed(f"Docker did not describe the network {network}: {(r.stderr or '').strip()[-300:]}")
    try:
        found = json.loads(r.stdout or "[]")
    except ValueError as e:
        raise NetworkFailed(f"Docker described the network {network} in a way the platform cannot read") from e
    return found[0] if isinstance(found, list) and found and isinstance(found[0], dict) else None


def _ours(net: dict, tool: str | None = None) -> bool:
    labels = net.get("Labels") or {}
    return labels.get(INSTALL_LABEL) == config.INSTALL_ID and (tool is None or labels.get(TOOL_LABEL) == tool)


def ensure(manifest) -> None:
    """The tool's network made when missing, with a ``/24`` of the tools'
    pool, and the platform's container on it under its service name, before
    the tool's compose start. Nothing on bare metal, for a tool the platform
    does not drive, or where the tools share one network. Raises
    ``NotAnswered`` or ``NetworkFailed``."""
    from services.containers import lifecycle
    if not deployment.in_docker_compose() or not lifecycle.managed(manifest):
        return
    own = own_container()
    if not own:
        return
    if _join_owed:
        join_all()
    network = name_of(manifest)
    net = _inspect(network)
    if net is None:
        _create(network, manifest.name)
        net = _inspect(network) or {}
    elif not _ours(net, manifest.name):
        raise NetworkFailed(f"The network {network} is not this tool's on this install. Remove it or rename it.")
    if own not in (net.get("Containers") or {}):
        _connect(network, own)


def _create(network: str, tool: str) -> None:
    """One ``docker network create``; a subnet Docker refuses for an overlap
    is tried once more with the next free one."""
    from services.mcp import compose_rewrite
    refused: list[str] = []
    for _attempt in (1, 2):
        subnet = compose_rewrite._pin_subnet(network, None, refused=tuple(refused))
        if not subnet:
            raise NetworkFailed(
                f"No free network is left in the tools' range, {config.OTODOCK_MCP_ADDRESS_POOL}. "
                "An admin can set a wider OTODOCK_MCP_ADDRESS_POOL.")
        try:
            r = _docker("network", "create", "--driver", "bridge", "--subnet", subnet,
                        "--label", f"{INSTALL_LABEL}={config.INSTALL_ID}", "--label", f"{TOOL_LABEL}={tool}",
                        network)
        except (OSError, subprocess.SubprocessError) as e:
            raise NetworkFailed(f"Docker did not make the network {network}: {e}") from e
        if r.returncode == 0 or "already exists" in (r.stderr or "").lower():
            logger.info("Docker tool %s: its network %s made on %s", tool, network, subnet)
            return
        if "overlap" not in (r.stderr or "").lower():
            break
        refused.append(subnet)
    raise NetworkFailed(f"Docker did not make the network {network}: {(r.stderr or '').strip()[-300:]}")


def _connect(network: str, own: str) -> None:
    try:
        r = _docker("network", "connect", "--alias", config.PROXY_SERVICE_NAME, network, own)
    except (OSError, subprocess.SubprocessError) as e:
        raise NetworkFailed(f"The platform did not join the network {network}: {e}") from e
    if r.returncode != 0 and "already exists" not in (r.stderr or "").lower():
        raise NetworkFailed(f"The platform did not join the network {network}: {(r.stderr or '').strip()[-300:]}")


def join_all() -> None:
    """At the boot: the platform's container joins every network that carries
    this install's label. A join that does not end is owed (``_join_owed``):
    the next start that finds the platform's container makes it."""
    global _join_owed
    if not deployment.in_docker_compose():
        return
    _join_owed = True
    try:
        own = own_container()
        if not own:
            _join_owed = False
            return
        r = _docker("network", "ls", "--filter", f"label={TOOL_LABEL}", "--format", "{{.Name}}")
        if r.returncode != 0:
            raise NetworkFailed((r.stderr or "").strip()[-300:])
        for network in r.stdout.split():
            net = _inspect(network)
            # Every install on this Docker labels its tools' networks: only
            # this install's own are joined (``_ours``).
            if net is not None and _ours(net) and own not in (net.get("Containers") or {}):
                _connect(network, own)
        _join_owed = False
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        logger.warning("The platform did not join its tools' networks: %s. The next start that finds "
                       "its container joins them.", e)


def remove(manifest) -> None:
    """After the tool's ``compose down`` at its removal: the platform leaves
    its network and removes it. Only this install's network of that tool;
    a failure is logged, never raised."""
    if not deployment.in_docker_compose():
        return
    network = name_of(manifest)
    try:
        net = _inspect(network)
        if net is None or not _ours(net, manifest.name):
            return
        for cid in (net.get("Containers") or {}):
            _docker("network", "disconnect", "--force", network, cid)
        r = _docker("network", "rm", network)
        if r.returncode != 0:
            logger.warning("Docker tool %s: its network %s was not removed: %s",
                           manifest.name, network, (r.stderr or "").strip()[-300:])
            return
        from services.mcp import compose_rewrite
        compose_rewrite._picked_subnets.pop(network, None)   # its /24 free for the next tool
        logger.info("Docker tool %s: its network %s removed", manifest.name, network)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        logger.warning("Docker tool %s: its network %s was not removed: %s", manifest.name, network, e)


async def joined() -> None:
    """The door's wait, before its first dial of a tool at the boot, for the
    platform to join its networks (``boot``); bounded by ``JOIN_WAIT_S``,
    after which no call waits again. Nothing to wait for on bare metal."""
    if _joined.is_set() or not deployment.in_docker_compose():
        return
    if not await asyncio.to_thread(_joined.wait, JOIN_WAIT_S):
        logger.warning("The platform had not joined its tools' networks after %.0f s; calls go on", JOIN_WAIT_S)
        _joined.set()


def boot() -> None:
    """A Docker install's boot: the platform joins its networks, the door may
    dial, then every tool whose compose file changed moves (``move``)."""
    try:
        join_all()
    finally:
        _joined.set()
    from concurrent.futures import ThreadPoolExecutor

    from services.containers import lifecycle
    from services.mcp import docker_manager, mcp_registry
    tools = [m for m in mcp_registry.get_all_manifests().values() if lifecycle.managed(m)]
    with ThreadPoolExecutor(max_workers=docker_manager._BRINGUP_WORKERS, thread_name_prefix="tool-move") as pool:
        for future in [pool.submit(move, m) for m in tools]:
            if (exc := future.exception()) is not None:
                logger.error("A Docker tool did not move: %r", exc, exc_info=exc)


def move(manifest) -> None:
    """One tool at the boot, under its lock, when its compose file changed
    since its containers were made: a tool that runs is made again as a
    whole from the images on this host (``docker_manager.restart_container``,
    no pull); of a tool that sleeps, the helpers that still run are made
    again alone (``_move_helpers``), and its own service moves at its next
    wake. A tool that does not run is left as it is. One that answers to
    another tool's service name or to a platform service's name is stopped,
    so nothing of it answers there; its page says why and the admins are
    told. Any other refusal of its file leaves it running as it is and tells
    the admins."""
    from services.containers import state
    from services.mcp import compose_rewrite, docker_manager
    with state.of(manifest.name).lock:
        status, _images = docker_manager.container_state(manifest)
        helpers = [] if status in docker_manager.PRESENT else _running_helpers(manifest)
        if status not in docker_manager.PRESENT and not helpers:
            return
        try:
            compose_rewrite.check_start(manifest)
        except NotAnswered:
            return
        except compose_rewrite.NameClash as e:
            docker_manager.stop_container(manifest)
            state.failed_start(manifest.name, str(e))
            logger.warning("Docker tool %s: stopped at the boot: %s", manifest.name, e)
            _tell(manifest, "stopped", "A Docker tool was stopped", STOPPED_NOTICE, str(e))
            return
        except ValueError as e:
            logger.warning("Docker tool %s: left running as it is at the boot: %s", manifest.name, e)
            _tell(manifest, "refused", "A Docker tool was not moved", REFUSED_NOTICE, str(e))
            return
        if not docker_manager._compose_drifted(manifest):
            return
        if status in docker_manager.PRESENT:
            logger.info("Docker tool %s: its compose file changed, made again", manifest.name)
            docker_manager.restart_container(manifest)
        else:
            _move_helpers(manifest, helpers)


def _move_helpers(manifest, helpers: list[str]) -> None:
    """A sleeping tool's running helpers made again alone, on its network.
    Its caller holds the tool's lock."""
    from services.mcp import docker_manager
    try:
        ensure(manifest)
        rc, err = docker_manager._run_up(
            manifest, ["up", "-d", "--no-build", "--pull", "never", "--force-recreate", "--no-deps", *helpers],
            120)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        rc, err = 1, f"{type(e).__name__}: {e}"
    if rc != 0:
        logger.warning("Docker tool %s: its helpers %s did not move: %s", manifest.name, helpers, err[-300:])
    else:
        logger.info("Docker tool %s: its helpers %s moved; it moves at its next wake", manifest.name, helpers)


def _tell(manifest, kind: str, title: str, notice: str, why: str) -> None:
    """The admins told of a tool the boot stopped or left as it is."""
    from services.notifications import notification_manager
    notification_manager.fire_from_thread(
        title=title, body=notice.format(tool=manifest.name, why=why),
        severity="warning", scope="admin", source="platform", source_id=f"tool-networks/{kind}/{manifest.name}")


def _running_helpers(manifest) -> list[str]:
    """The services of the tool other than its own that run now."""
    from services.mcp import docker_manager
    target = docker_manager._target_service(manifest)
    try:
        r = _docker(*docker_manager._compose_cmd(manifest, "ps", "--format", "json")[1:])
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in (r.stdout or "").splitlines() if r.returncode == 0 else []:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return sorted({str(c.get("Service")) for c in rows if isinstance(c, dict) and c.get("Service")
                   and c.get("Service") != target and docker_manager._judge_rows([c])[0] in docker_manager.PRESENT})


def reset_for_tests(own: object = "") -> None:
    """``own``: the answer a test starts from ("" the shared network, as a box
    with no Docker stack; ``_UNASKED`` to read it). Joined."""
    global _own, _join_owed
    _own = own
    _join_owed = False
    _joined.set()

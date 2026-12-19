"""A Docker-Compose install's wiring: the socket proxy, the proxy's service name, the shared network
and agents volume, and the Docker tools' address pool, local build and memory limit."""

from config_env import _cfg, _cfg_bool, _cfg_int

# --- T2 (Docker-Compose) service-DNS + daemon wiring ---
# All of these are consumed ONLY when RUNNING_IN_DOCKER is true (see
# ``core/config/deployment.py``); on bare-metal (T1) they are inert, so the defaults
# never affect the live native install. They describe the shared Docker-Compose
# topology: a containerised proxy that drives the Docker daemon through a
# read-restricted socket-proxy and reaches its Docker MCPs by service-DNS on a
# shared network.
#
#   DOCKER_SOCKET_PROXY_HOST/PORT — the Tecnativa docker-socket-proxy the proxy
#     points ``DOCKER_HOST`` at instead of a local ``/var/run/docker.sock``.
#   PROXY_SERVICE_NAME            — the proxy's own service-DNS name; Docker MCPs
#     (and Collabora) reach the proxy here on their callbacks instead of
#     ``host.docker.internal``.
#   OTODOCK_NETWORK               — the shared user-defined network every MCP
#     container joins (used by the T2 compose rewrite in a later sub-step).
#   OTODOCK_AGENTS_VOLUME         — the platform's shared agents named volume
#     (`otodock-agents` in the shipped compose; `name:` is pinned there). The
#     T2 compose rewrite maps an MCP's `${HOST_AGENTS_DIR}` agents-tree bind
#     onto this volume so sidecars see the real agent files — the host path a
#     containerised proxy would hand them is an empty auto-created dir.
DOCKER_SOCKET_PROXY_HOST = _cfg("DOCKER_SOCKET_PROXY_HOST", "docker-socket-proxy")


DOCKER_SOCKET_PROXY_PORT = _cfg_int("DOCKER_SOCKET_PROXY_PORT", 2375)


PROXY_SERVICE_NAME = _cfg("PROXY_SERVICE_NAME", "otodock-proxy")


OTODOCK_NETWORK = _cfg("OTODOCK_NETWORK", "otodock")


OTODOCK_AGENTS_VOLUME = _cfg("OTODOCK_AGENTS_VOLUME", "otodock-agents")


# --- Docker-MCP address pool (T1 self-sufficiency) ---
# OtoDock pins the subnet of every per-MCP bridge it creates on bare-metal (T1)
# to a unique /24 carved from this pool, via a generated docker-compose.override.yml
# (see services/mcp/compose_rewrite.ensure_t1_override). This is what stops a busy host
# — where Docker's 172.16/12 default pools are exhausted — from auto-allocating a
# 192.168.x bridge that overlaps the operator's LAN and black-holes their route.
# No private range is universally safe, so it's an operator knob: change it if
# 10.201.0.0/16 overlaps your LAN/VPN. (T2 already routes MCPs onto OTODOCK_NETWORK;
# T3/cloud has no local bridges.)
OTODOCK_MCP_ADDRESS_POOL = _cfg("OTODOCK_MCP_ADDRESS_POOL", "10.201.0.0/16")


# Force a local `docker build` of Docker MCPs on T1 instead of pulling the catalog's
# pre-built `server.image` (for Dockerfile iteration in dev). Default = prefer pull.
OTODOCK_MCP_BUILD_LOCAL = _cfg_bool("OTODOCK_MCP_BUILD_LOCAL", False)


# Default memory bound injected into every docker-MCP container whose compose
# declares no limit of its own (an MCP's explicit mem_limit / deploy limit
# always wins). Guards the platform against a leaky community sidecar eating
# the host's RAM and vetoing all session admission (Gate 2 reads live
# MemAvailable). Injected with memswap_limit = mem_limit — no swap growth, a
# runaway container OOM-restarts instead of thrashing the host. '0'/'none'
# disables injection.
OTODOCK_MCP_DEFAULT_MEM_LIMIT = _cfg("OTODOCK_MCP_DEFAULT_MEM_LIMIT", "2g")

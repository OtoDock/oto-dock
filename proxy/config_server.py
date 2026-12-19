"""The proxy's own listener (port, host), how long a drain waits for open work, and the check of an
https public address served from a container with no trusted proxy."""

from config_env import _cfg, _cfg_int
from config_rules import _boot_note

# Server
PORT = _cfg_int("PROXY_PORT", 8400)


HOST = _cfg("PROXY_HOST", "0.0.0.0")


# How long a drain waits for open work before a stop or an update, in
# seconds. 0: no wait, new work is held and the stop cuts what is open.
DRAIN_BOUND_S = _cfg_int("OTODOCK_DRAIN_BOUND_S", 600, minimum=0)


def untrusted_edge(in_docker: bool, public_url: str, trusted: list[str]) -> bool:
    """In a container the edge never connects from 127.0.0.1, so an https
    public URL with no TRUSTED_PROXY means every visitor shares the edge's
    address (the admin's forwarding warnings carry it too)."""
    return in_docker and public_url.strip().lower().startswith("https://") and not trusted


def _warn_untrusted_edge(in_docker: bool, public_url: str, trusted: list[str]) -> bool:
    """``untrusted_edge``, said at boot and never refused: fronted installs
    must still start."""
    if not untrusted_edge(in_docker, public_url, trusted):
        return False
    _boot_note(
        "ERROR: DASHBOARD_PUBLIC_URL is https but TRUSTED_PROXY is empty: behind a "
        "reverse proxy every visitor shares its address, so one person's failed "
        "logins lock everyone out. In .env set TRUSTED_PROXY to the address the "
        "reverse proxy connects from: for one on this host, the otodock network's "
        "gateway (docker network inspect otodock -f "
        "'{{(index .IPAM.Config 0).Gateway}}', 10.200.0.1 by default) with the "
        "proxy port published on 127.0.0.1 only; for one on another machine, its IP."
    )
    return True

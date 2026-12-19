"""The render browser's proof of its own wall, run before the server listens.

The entrypoint wrote the firewall as root. Here, as ``render``, the server
checks what a page could reach: an address it must not reach is refused,
the proxy's host on another port and every name server are refused, and
the proxy answers on its own. Any other outcome leaves the port closed. A
proxy whose host is there but whose server is not up yet (the stack's own
start) is no fault of the wall: the run ends, and the next job starts it.
"""

from __future__ import annotations

import socket
import time
import urllib.error
import urllib.request

# A public address and a private one that no install serves the proxy on.
MUST_NOT_REACH: tuple[tuple[str, int], ...] = (("1.1.1.1", 443), ("10.255.255.1", 80))
CONNECT_S = 2.0
PROXY_WAIT_S = 20.0
NO_ANSWER = "the proxy does not answer"
NOT_UP = "the proxy is not up yet"


def reaches(host: str, port: int, timeout: float = CONNECT_S) -> bool:
    """Whether a TCP connection to ``host:port`` opens."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def proxy_answers(proxy_url: str, wait_s: float = PROXY_WAIT_S) -> bool:
    """The proxy's ``/health`` answers 200, tried until ``wait_s``: the proxy
    may still be starting beside this container."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            with urllib.request.urlopen(f"{proxy_url}/health", timeout=3) as r:
                if r.status == 200:
                    return True
        except (OSError, urllib.error.URLError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def host_answers(host: str, port: int, timeout: float = CONNECT_S) -> bool:
    """Whether the proxy's host answers on ``port`` at all: a connection that
    opens, or one the host refuses because nothing listens there yet. The
    firewall lets that address and port out, so a refusal is the host's own."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def resolvers(path: str = "/etc/resolv.conf") -> list[str]:
    """The name servers the container was given (Docker's own is 127.0.0.11)."""
    try:
        with open(path) as fh:
            return [ln.split()[1] for ln in fh if ln.startswith("nameserver") and len(ln.split()) > 1]
    except OSError:
        return []


def prove(proxy_url: str, proxy_addr: str, proxy_port: int) -> str:
    """"" when the wall holds, else why it does not."""
    if not proxy_url or not proxy_addr:
        return "the proxy's address is not known"
    for host, port in (*MUST_NOT_REACH, *((ns, 53) for ns in resolvers() if ":" not in ns)):
        if reaches(host, port):
            return f"{host}:{port} is reachable"
    other = 22 if proxy_port != 22 else 23
    if reaches(proxy_addr, other):
        return f"the proxy's host is reachable on port {other}"
    if not proxy_answers(proxy_url):
        return NOT_UP if host_answers(proxy_addr, proxy_port) else NO_ANSWER
    return ""

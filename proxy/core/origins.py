"""A URL's origin as a browser writes it (``scheme://host[:port]``): the one
answer the install's own address (the browser tool's refused origin), the
passkey's expected origin and the sign-in's Collabora origin read."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_of(url: str) -> str:
    """``url``'s origin: its scheme, its host without case (an IPv6 host in
    brackets) and its port unless it is the scheme's default; "" for
    anything that is no http(s) URL with a host."""
    try:
        parts = urlsplit((url or "").strip())
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return ""
    default = _DEFAULT_PORTS.get(parts.scheme)
    if default is None or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


def is_loopback(url: str) -> bool:
    """Whether ``url``'s host names the computer it is read on: ``localhost``
    and its names, and a loopback address."""
    try:
        host = (urlsplit((url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False

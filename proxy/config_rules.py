"""The settings' rules that read no key, imported first: the boot note written before logging
exists, the Collabora TLS termination an address implies and the address its port is published
on, the parse of the forced settings, and the phone audio socket's default host."""

import json
import sys


def _boot_note(msg: str) -> None:
    """Import-time boot notice — logging isn't configured yet, so write to
    stderr, which reaches the container/systemd log."""
    sys.stderr.write(msg + "\n")


def collabora_ssl_termination_for(url: str) -> str:
    """Collabora's ``ssl.termination`` for a public URL: ``true`` for https."""
    return "true" if (url or "").strip().lower().startswith("https://") else "false"


# --- Operator-forced platform settings (managed / OtoDock-cloud installs) ---
# A JSON object in config.env that pins selected ``platform_settings`` keys the
# customer-admin must NOT change (e.g. {"session_retention_enabled":true,
# "session_retention_days":"60","smtp_host":"...","password_min_score":"3"}).
# Read ONCE at startup and overlaid on every platform-setting read in
# ``storage.database`` (so EVERY consumer honors it uniformly), surfaced as
# ``forced_keys`` in the admin settings API (UI locks/hides them), and ignored
# on write. Fail-safe: unset / blank / invalid JSON / non-object → {} (no-op).
# A JSON true or false on a switch is stored in that switch's own words
# (configuration/setting_switches.py); on any other key it stays "1" or "", so
# a number or text setting forced with false keeps its default.
# NOTE: never put ``license_key`` here — that would freeze the relay re-issue
# adoption; use OTODOCK_LICENSE_KEY (a one-time seed) instead.
def _parse_forced_settings(raw: str) -> dict[str, str]:
    from configuration.setting_switches import stored_word
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in data.items():
        key = str(k)
        if not isinstance(v, bool):
            out[key] = str(v)
            continue
        word = stored_word(key, v)
        if word is None:
            _boot_note(f"OTODOCK_FORCED_SETTINGS: {key} is not an on/off setting, so its true is "
                       "stored as \"1\" and its false as \"\". Write its value in quotes.")
            word = "1" if v else ""
        out[key] = word
    return out


# Host Asterisk dials to reach the phone server's AudioSocket listener — the
# dial target baked into the generated dialplan snippet. This is NOT the bind
# address (``phone_audiosocket_host`` = 0.0.0.0 stays the listener bind) and NOT
# the PBX address; it's *this* machine's address as reached by the PBX.
#
# Auto-derived: the machine's primary outbound IP (reachable by a same-host PBX
# at its own LAN IP and by a bridged PBX VM); falls back to 127.0.0.1.
#
# Docker NOTE: inside a container this resolves to the *container* IP, which an
# external/host Asterisk can't reach — the compose/setup MUST set
# OTO_AUDIOSOCKET_PUBLIC_HOST to the host's reachable address.
def _default_audiosocket_public_host() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))  # no traffic; selects the default-route iface
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip or "127.0.0.1"
    except OSError:
        return "127.0.0.1"


def collabora_bind_ip_for(value: str) -> str:
    """The host address a bare-metal install publishes Collabora's port 9981
    on: an IP address as given, else loopback. Only the proxy on this host
    needs that port; a reverse proxy on another host (subdomain mode) needs
    0.0.0.0 or this host's LAN address."""
    import ipaddress

    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return "127.0.0.1"

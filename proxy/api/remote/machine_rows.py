"""A machine row as the API answers it: the live status laid over the stored one, the CLI
pins its cards judge, its browser fields; and the refusal a compute machine's row gives a
setting it does not take."""

from api.remote.machine_update import machine_update_state
from core import placement
from services.remote import tools_ahead
from services.remote.remote_status import get_live_machine_status
from storage import remote_store


def _refuse_compute_row(machine: dict) -> None:
    """A route that checks the row's scope before the store does: a compute
    machine answers with its own sentence, never another machine's."""
    if placement.machine_is_compute(machine):
        raise remote_store.ComputeMachineRefused(remote_store.COMPUTE_SETTING_REFUSED)


def _merge_live_status(machine: dict) -> dict:
    """Overlay in-memory WS status over the DB row so clients see reality.

    The DB `status` column is updated on lifecycle events only and lags the
    live connection state. Callers should never return the raw DB `status`
    to API clients; use this wrapper instead.

    Runs on the loop: the row the caller already holds is handed to the
    status helper so it never re-reads the store for an offline machine.
    """
    live = get_live_machine_status(machine["id"], machine=machine)
    machine["status"] = live["state"]
    machine["last_heartbeat_age_s"] = live["last_heartbeat_age_s"]
    machine["reachable"] = live["reachable"]
    machine["link_ok"] = live["link_ok"]
    machine["link_down_s"] = live["link_down_s"]
    machine["link_error"] = live["link_error"]
    if live["last_seen_iso"]:
        machine["last_seen"] = live["last_seen_iso"]
    machine["tools_ahead"] = tools_ahead.card(machine["id"])  # what its card says is installing
    from core.remote.satellite_connection import get_connection_manager
    machine["update_state"] = machine_update_state(
        machine["id"], machine, get_connection_manager().get_connection(machine["id"]))
    return machine


def _cli_pins_by_binary() -> dict[str, str]:
    """``{binary: pinned version}`` for every engine with a CLI — the machine
    cards judge ``capabilities.cli_status`` (keyed by binary name) against
    these: the pin the machine's satellite was sent (``_cli_pins`` in the
    satellite socket). Read at call time, never frozen at import."""
    from core.session.session_manager import get_all_layers
    return {
        layer.capabilities.runtime.binary: layer.pinned_cli_version()
        for layer in get_all_layers().values()
        if layer.capabilities.runtime.binary
    }


def _shape_browser_fields(machine: dict) -> None:
    """Public shape of the own-browser columns on a machine row: the mode
    normalised, the token reduced to a presence flag (the ciphertext never
    leaves the store), the unattended permission and the profile."""
    machine["browser_mode"] = remote_store._parse_browser_mode(machine.get("browser_mode"))
    machine["browser_extension_token_set"] = bool(machine.get("browser_extension_token_set"))
    machine["browser_unattended"] = bool(machine.get("browser_unattended"))
    machine["browser_profile"] = str(machine.get("browser_profile") or "")

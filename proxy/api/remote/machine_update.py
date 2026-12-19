"""Where a paired machine stands on the satellite version the platform sends.

One reading, ``machine_update_state``, for both update-now routes, the push over
the socket (``remote_machines.push_update_online``) and every machine row, so
the card and a press never disagree; ``update_refusal`` is a press's answer.
"""

import asyncio
import json
import logging

from core import placement

logger = logging.getLogger("otodock.remote-machines")

#: The refusal of an update to a machine on a plaintext link, in the words of
#: the auth path's (``ws/satellite.py``): the satellite takes no code over it.
_PLAINTEXT_UPDATE_REFUSAL = (
    "This machine's link is plaintext, so no update is pushed to it: "
    "re-run the installer there."
)


def _plaintext_link(conn, machine: dict) -> bool:
    """Whether the machine runs on a plaintext link it opted into
    (``insecure_transport``): the live connection's capabilities, else the
    ones it last reported (the row's JSON column)."""
    if conn is not None:
        caps = getattr(conn, "capabilities", None) or {}
    else:
        caps = machine.get("capabilities") or {}
        if isinstance(caps, str):
            try:
                caps = json.loads(caps)
            except ValueError:
                caps = {}
    return isinstance(caps, dict) and bool(caps.get("insecure_transport"))


class UpdateRefused(Exception):
    """An update the machine's state refuses. The message is the sentence a
    press is answered with."""


def machine_update_state(machine_id: str, machine: dict, conn) -> str:
    """Where the machine stands on the version the platform sends, the one
    reading of it the update-now routes, the push over the socket and the
    machine cards share (``conn``: its live connection, None when away):

    ``""`` no update is offered (no satellite source, a compute machine);
    ``current`` it runs that version or newer (a live connection's version
    decides over the row's); ``running`` an update sent to it has not ended
    (``MachineLinks.update_running``); ``manual`` its link is plaintext, so
    only the installer updates it; ``refused`` away because its last sign-in
    was refused for a version below the platform's minimum
    (``machine_away.note_refused``), no session runs there until it updates;
    ``queued`` away with an update waiting for its next connect; ``waiting``
    the update waits for its sessions to end; ``available`` anything else,
    an unknown version included."""
    from core.remote.satellite_connection import get_connection_manager
    from ws.satellite import SATELLITE_VERSION_LATEST, _version_at_least
    latest = SATELLITE_VERSION_LATEST
    if latest is None or placement.machine_is_compute(machine):
        return ""
    if conn is not None and _version_at_least(str(getattr(conn, "satellite_version", "") or ""), latest):
        return "current"
    links = get_connection_manager().links
    if links.update_running(machine_id):
        return "running"
    if conn is None and _version_at_least(str(machine.get("satellite_version") or ""), latest):
        return "current"
    if _plaintext_link(conn, machine):
        return "manual"
    from services.remote import machine_away
    refused = machine_away.refused_version(machine_id) if conn is None else None
    if refused is not None and refused[1]:
        return "manual"
    if refused is not None and not machine.get("pending_update"):
        return "refused"
    if conn is None and machine.get("pending_update"):
        return "queued"
    if conn is not None and links.update_waiting(machine_id):
        return "waiting"
    return "available"


#: A press without "anyway" while an update already waits for the work on the
#: machine to end (``remote_machines._do_trigger_update_now``; the idle hook's
#: push of that same update is never refused for it).
ALREADY_WAITING = "An update already waits for the work on this computer to end."


def runs_work(machine_id: str, conn) -> bool:
    """Whether the connected machine runs work an update would cut: the live
    sessions and terminals of its last report (the sign-in's count until a
    heartbeat brings one), or a session start on its way. A machine that
    reports no count runs none that the platform knows of."""
    from core.remote.satellite_connection import get_connection_manager
    if get_connection_manager().links.starting(machine_id):
        return True
    return bool(getattr(conn, "sessions_reported", False)) and int(getattr(conn, "reported_sessions", 0) or 0) > 0


def update_refusal(state: str) -> str:
    """The sentence a press is answered with in ``state``, ``""`` when the
    update may go."""
    if state == "current":
        from ws.satellite import SATELLITE_VERSION_LATEST
        return f"This machine already runs the newest version, {SATELLITE_VERSION_LATEST}."
    return {
        "running": "This machine is already updating.",
        "manual": _PLAINTEXT_UPDATE_REFUSAL,
        "queued": "An update is already queued for this machine. It runs when the machine connects.",
    }.get(state, "")


# --- A paired computer below the platform's floor that cannot update by itself ---

#: Why such a computer cannot update by itself, and the step each needs.
PLAINTEXT, UPDATES_OFF, UPDATES_PAUSED = "plaintext", "updates-off", "updates-paused"
_STEP = {
    UPDATES_OFF: "{label}: automatic updates are off. {press}.",
    PLAINTEXT: "{label}: its link is not encrypted. {install}.",
    UPDATES_PAUSED: "{label}: its update failed twice. {press}. If it fails again, {again}.",
}
#: Who takes the step, in each notice's words: an admin on a platform
#: machine's card, the owner in their Settings, and, in the admins' notice,
#: the user who paired a person's own computer, which only that user updates
#: (the admin page offers Remove alone for it).
_ADMIN, _OWNER, _ITS_OWNER = "admin", "owner", "its-owner"
_PRESS = {
    _ADMIN: "Press Update now on its card",
    _OWNER: "Press Update now in Settings, under Remote Machines",
    _ITS_OWNER: "The user who paired it can press Update now in their Settings, under Remote Machines",
}
_INSTALL = {
    _ADMIN: ("Run the OtoDock installer on it again", "run the OtoDock installer on it again"),
    _OWNER: ("Run the OtoDock installer on it again", "run the OtoDock installer on it again"),
    _ITS_OWNER: ("The user who paired it can run the OtoDock installer on it again",
                 "they can run the OtoDock installer on it again"),
}
ADMINS_TITLE = "Computers that need an update"
OWNER_TITLE = "Your computer needs an update"
#: The platform setting that remembers who was told: ``{"floor": ..., "told": [machine ids]}``.
TOLD_SETTING = "machines_below_floor.told"


def stuck_kind(machine: dict) -> str:
    """Why a paired computer below the platform's floor cannot update by
    itself, or ``""``. It signed in at least once (its row holds a version),
    that version is below ``MIN_SATELLITE_VERSION``, and its link is
    plaintext, or nothing is queued and its automatic updates are off or
    paused after rollbacks of the newest version. A compute machine, one that
    never signed in and one that takes the update at its next sign-in give
    ``""``."""
    from ws.satellite import (
        MIN_SATELLITE_VERSION,
        SATELLITE_VERSION_LATEST,
        _version_at_least,
        auto_update_paused,
    )
    version = str(machine.get("satellite_version") or "")
    if not version or placement.machine_is_compute(machine) or _version_at_least(version, MIN_SATELLITE_VERSION):
        return ""
    if _plaintext_link(None, machine):
        return PLAINTEXT
    if machine.get("pending_update"):
        return ""
    if not machine.get("auto_update_enabled", True):
        return UPDATES_OFF
    if auto_update_paused(machine, SATELLITE_VERSION_LATEST):
        return UPDATES_PAUSED
    return ""


def load_refused() -> int:
    """At the platform's start, before it serves: each paired computer that
    cannot update by itself (``stuck_kind``) reads as refused for its version
    (``machine_away.note_refused``), so a chat aimed at it is told what it
    needs before the computer tries to sign in. Reads the store. A row it
    cannot read is left to that computer's sign-in, and the start goes on.
    Returns how many."""
    from services.remote import machine_away
    from storage import remote_store
    count = 0
    for machine in remote_store.get_all_remote_machines():
        try:
            kind = stuck_kind(machine)
            if kind:
                machine_away.note_refused(str(machine["id"]), str(machine.get("satellite_version") or ""),
                                          plaintext=kind == PLAINTEXT, own=placement.machine_is_personal(machine))
                count += 1
        except Exception:  # noqa: BLE001  # one row never stops the platform's start
            logger.warning("Paired computer %s: its row could not be read at the start; its sign-in decides",
                           machine.get("id"), exc_info=True)
    return count


_told_lock = asyncio.Lock()
#: Whether the platform's start has named the computers below the floor. A
#: refused sign-in names nothing before it: every computer that signs in
#: within the start's first seconds is in the start's one list.
_named_at_start = False


async def tell_below_floor(machines: list[dict] | None = None) -> str | None:
    """Tell the admins, in one notice, which paired computers below the
    platform's floor cannot update by themselves and the step each needs, and
    the owner of each person's computer in one notice of their own. Each
    computer is told once per floor (``TOLD_SETTING``), the first time it
    meets the rule: at the platform's start (``machines`` None, every row)
    and at a sign-in refused for its version (``machines``, its row as that
    sign-in reads it). A sign-in refused before the start's step ran names
    nothing: that step names it in its one list. A notice that fails is told
    again at the next call."""
    from services.notifications import notification_manager
    from storage import remote_store
    from storage.db_settings import get_platform_setting, set_platform_setting
    from ws.satellite import MIN_SATELLITE_VERSION
    global _named_at_start
    async with _told_lock:
        if machines is not None and not _named_at_start:
            return None
        _named_at_start = True
        rows = machines if machines is not None else await asyncio.to_thread(remote_store.get_all_remote_machines)
        stuck = [(m, kind) for m in rows if (kind := stuck_kind(m))]
        try:
            mark = json.loads(await asyncio.to_thread(get_platform_setting, TOLD_SETTING) or "{}")
        except ValueError:
            mark = {}
        told = set(mark.get("told") or []) if mark.get("floor") == MIN_SATELLITE_VERSION else set()
        new = [(m, kind) for m, kind in stuck if str(m["id"]) not in told]
        if not new:
            return None

        def line(machine: dict, kind: str, who: str) -> str:
            install, again = _INSTALL[who]
            return _STEP[kind].format(label=machine.get("name") or "A computer", press=_PRESS[who],
                                      install=install, again=again)

        def admins_line(machine: dict, kind: str) -> str:
            return line(machine, kind, _ITS_OWNER if placement.machine_is_personal(machine) else _ADMIN)
        await notification_manager.fire_notification(
            title=ADMINS_TITLE, body="\n".join(admins_line(m, k) for m, k in new),
            severity="warning", scope="admin", source="platform", source_id="machines-below-floor",
            href="/admin/remote-machines",
        )
        for machine, kind in new:
            if placement.machine_is_personal(machine) and machine.get("registered_by"):
                await notification_manager.fire_notification(
                    title=OWNER_TITLE, body=line(machine, kind, _OWNER), severity="warning",
                    scope="user", target=str(machine["registered_by"]), source="platform",
                    source_id=f"machines-below-floor/{machine['id']}", href="/user-settings/remote-machines",
                )
        told |= {str(m["id"]) for m, _kind in new}
        await asyncio.to_thread(set_platform_setting, TOLD_SETTING,
                                json.dumps({"floor": MIN_SATELLITE_VERSION, "told": sorted(told)}))
        return f"{len(new)} computer(s) below the floor named"

"""What follows a machine's removal: the notice to the owner of a user-paired machine an
admin removed, and the satellite told to uninstall itself before its socket closes."""

import contextlib
import logging

logger = logging.getLogger("otodock.remote-machines")


async def _notify_owner_machine_removed(machine: dict, owner_sub: str) -> None:
    """Tell the owner of a user-paired machine that an admin removed it — the
    notification path the admin offline alerts use. A delivery failure never
    fails the delete (the row is already gone)."""
    from services.notifications import notification_manager

    name = machine.get("name") or str(machine.get("id") or "")[:8]
    try:
        await notification_manager.fire_notification(
            title=f"Remote machine removed: {name}",
            body=(
                f"An admin removed your remote machine {name}. The satellite "
                "uninstalls itself from it. Your agents run in their default place "
                "until you pair a machine again."
            ),
            severity="warning", scope="user", target=owner_sub,
            source="satellite", source_id=str(machine.get("id") or ""),
        )
    except Exception:
        logger.exception(
            "Failed to notify %s that their machine was removed", owner_sub[:16],
        )


async def _trigger_self_uninstall(machine_id: str) -> None:
    """Send an ``uninstall`` WS message to the satellite if connected, then
    deregister so the WS closes cleanly. No-op when the satellite is offline
    — the WS handler's machine_id-not-found branch fires the same cleanup
    via close code 4006 on the next reconnect attempt.

    Uses direct ``ws.send_text`` (NOT the writer-task queue) so the message
    actually reaches the wire before we close the socket. Enqueueing then
    closing races the close ahead of the send — the writer wakes up with
    an already-closed socket and the uninstall message never transmits.
    """
    import asyncio as _asyncio
    import json as _json
    try:
        from core.remote.satellite_connection import get_connection_manager
        cm = get_connection_manager()
        conn = cm.get_connection(machine_id)
        if conn is None:
            return  # offline; will catch via close code 4006
        # Send the uninstall message directly + synchronously so the bytes
        # are on the wire before we close. Bypass the writer task queue.
        try:
            await conn.ws.send_text(_json.dumps({"type": "uninstall"}))
            # Tiny grace period to let the bytes flush — websockets buffers
            # the frame internally and `send_text` returns before TCP write.
            await _asyncio.sleep(0.2)
        except Exception:
            logger.exception(
                "Failed to send uninstall to satellite %s",
                machine_id[:8],
            )
        # Force-close the WS with code 4006 so the satellite knows the
        # machine was deleted (fallback path if uninstall message somehow
        # didn't arrive — satellite's WS client handles 4006 by running
        # self-uninstall too, belt-and-suspenders).
        with contextlib.suppress(Exception):
            await conn.ws.close(code=4006, reason="machine_deleted")
        await cm.deregister(machine_id)
    except Exception:
        logger.exception(
            "_trigger_self_uninstall failed for %s", machine_id[:8],
        )

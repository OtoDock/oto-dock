"""The frames the platform sends that the client's loop answers itself,
before it reads the next one: a mixin of ``ws_client.SatelliteWSClient``."""

import logging
import time

from ..background import spawn
from .lifecycle_update import (
    _self_uninstall_and_exit,
    _self_update_and_restart,
    claim_update,
    release_update,
)

logger = logging.getLogger("satellite")


async def _apply_update(msg: dict) -> None:
    """The update ``claim_update`` took for ``msg``, released when the apply
    comes back without the exit it ends in (a failed extract, a failed venv),
    so a later push can apply."""
    try:
        await _self_update_and_restart(msg)
    finally:
        release_update()


class WsFramesMixin:
    # The frames the loop answers itself, before it reads the next one: the
    # client's method for each.
    _INLINE_FRAMES = {
        "policy_update": "_frame_policy_update",
        "file_pull": "_frame_file_pull",
        "file_pull_cancel": "_frame_file_pull_cancel",
        "file_push": "_frame_file_push",
        "file_push_cancel": "_frame_file_push_cancel",
        "session_move": "_frame_session_move",
        "mcp_gateway_token": "_frame_gateway",
        "mcp_gateway_wipe": "_frame_gateway",
        "uninstall": "_frame_uninstall",
        "update_required": "_frame_update_required",
        "local_session_opened": "_frame_local_session_reply",
        "local_session_error": "_frame_local_session_reply",
        "local_session_listed": "_frame_local_session_reply",
        "http_response": "_frame_http_response",
        "http_response_chunk": "_frame_http_response",
        "pong": "_frame_pong",
        "platform_stopping": "_frame_platform_stopping",
    }

    async def _frame_policy_update(self, msg: dict) -> None:
        # Live policy refresh (admin / user toggled allow_full_fs or
        # device_grants from the dashboard). Stores into the same
        # local cache used at auth time so subsequent satellite_host
        # writes/reads + device-tool calls re-check the new policy.
        from ..host.satellite_policy import set_policy
        set_policy(msg.get("policy") or {})
        logger.info("Policy updated: %s", msg.get("policy"))

    async def _frame_file_pull(self, msg: dict) -> None:
        # Registered here, not at the task's first step: a cancel
        # read in the same batch as its pull must find it.
        task = spawn(self.sm.file_pull(msg, self), name="file_pull", owner="link")
        rid = msg.get("request_id", "")
        if rid:
            self.sm._pulls[rid] = task
            task.add_done_callback(
                lambda t, rid=rid: self.sm._pulls.pop(rid, None)
                if self.sm._pulls.get(rid) is t else None)

    async def _frame_session_move(self, msg: dict) -> None:
        # The session move (0.5.156). A pull is registered before the next
        # frame is read, as a file_pull is; a pushed chunk is written before
        # any await (the chunks arrive in order and must be written in
        # order); the other ops run as tasks of their own.
        from ..sessions import session_move as mv
        op = msg.get("op")
        if op == mv.OP_PULL:
            task = spawn(self.sm.session_move_pull(msg, self), name="session_move_pull", owner="link")
            rid = msg.get("request_id", "")
            if rid:
                self.sm._pulls[rid] = task
                task.add_done_callback(
                    lambda t, rid=rid: self.sm._pulls.pop(rid, None)
                    if self.sm._pulls.get(rid) is t else None)
        elif op == mv.OP_PUSH:
            await self.enqueue_send(self.sm.session_move_push(msg))
        else:
            spawn(self.sm.session_move(msg, self), name="session_move", owner="link")

    async def _frame_file_pull_cancel(self, msg: dict) -> None:
        # The platform gave up on a pull (0.5.137): stop producing.
        self.sm.file_pull_cancel(msg, self)

    async def _frame_file_push(self, msg: dict) -> None:
        # Judged and queued on the writer here, before the next frame is
        # read: a cancel read in the same batch as the push finds it. Only
        # the wait for its outcome is a task.
        spawn(self.sm.queue_push(msg, self), name="file_push", owner="link")

    async def _frame_file_push_cancel(self, msg: dict) -> None:
        # The platform gave up on a push or a delete with the link up: the
        # writer drops it before its commit. Inline, as a push is queued, so
        # a cancel read in the same batch as the frames it names finds them.
        self.sm.file_push_cancel(msg, self)

    async def _frame_gateway(self, msg: dict) -> None:
        # The credential gateway: a vendor token for a session,
        # pushed before its spawn and renewed under its lease, or
        # the wipe at the session's close. Handled inline so a push
        # that precedes the spawn frame lands first; acknowledged
        # so the proxy repeats a push the link dropped.
        if self.tunnel is not None:
            if msg["type"] == "mcp_gateway_token":
                ok = self.tunnel.gateway.table.push(msg)
            else:
                self.tunnel.gateway.table.wipe(msg)
                ok = True
        else:
            ok = False
        if msg.get("command_id"):
            await self.enqueue_send({
                "type": "ack", "command_id": msg["command_id"],
                "status": "ok" if ok else "error",
                **({} if ok else {"error": "gateway unavailable or frame incomplete"}),
            })

    async def _frame_uninstall(self, msg: dict) -> None:
        if self._takes_no_code:
            # Code and the end of the install never come over a
            # plaintext link: refused, said once.
            self._log_insecure_refusal("uninstall")
            return
        # Platform asked us to self-uninstall (admin/user
        # deleted the remote machine from the dashboard). Run
        # the uninstall script and exit cleanly.
        logger.info("Received uninstall command — self-cleaning")
        spawn(_self_uninstall_and_exit(), name="uninstall", owner="link")

    async def _frame_update_required(self, msg: dict) -> None:
        if self._takes_no_code:
            self._log_insecure_refusal("update_required")
            return
        # Auto-update: platform pushed a fresh
        # satellite tarball. Apply it atomically, restart
        # via systemd, the new code reconnects on the new
        # version. WS close 4007 is sent right after this
        # message by the proxy.
        refused = claim_update(msg)
        if refused:
            # The version running here, or a second push while one applies
            # (an older platform, a script, a replayed frame): read, so
            # answered, and dropped.
            logger.info("Update to %s not applied: %s", msg.get("target_version", "?"), refused)
            await self._acknowledge_update(msg)
            return
        logger.info(
            "Received update_required %s → %s — applying",
            msg.get("previous_version", "?"),
            msg.get("target_version", "?"),
        )
        # Say the push arrived before applying it: the proxy counts a
        # rollback only for a delivered push.
        try:
            await self._acknowledge_update(msg)
        except BaseException:
            release_update()
            raise
        spawn(_apply_update(msg), name="update", owner="link")
        # Then close the link: no frame reaches the program while its update
        # runs beside it, and it signs in again only once the update ended
        # (``update_settled``). The platform reads the close as any close; a
        # frame already on its way is still read while the close completes.
        ws = self._ws
        if ws is not None:
            spawn(ws.close(code=4007, reason="updating"), name="update_close", owner="link")

    async def _frame_local_session_reply(self, msg: dict) -> None:
        # otodock-CLI: response to our local_session_open / _list request.
        fut = self._local_session_futures.pop(msg.get("request_id", ""), None)
        if fut is not None and not fut.done():
            fut.set_result(msg)

    async def _frame_http_response(self, msg: dict) -> None:
        # Tunneled HTTP response — synchronous dispatch into
        # the matching pending stream's queue. Fast; no upstream
        # call from the satellite side.
        if self.tunnel is not None:
            self.tunnel.dispatch_response(msg)

    async def _frame_pong(self, msg: dict) -> None:
        """The heartbeat's answer: nothing to do."""

    async def _frame_platform_stopping(self, msg: dict) -> None:
        """The platform is about to stop and says for how long at most
        (0.5.170): the local link then tells a held call how long to hold
        (``hold_s`` on its 502 and 503). 0 takes an earlier frame back.
        Anything but an integer from 0 to 3600 is ignored."""
        raw = msg.get("back_within_s")
        if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 3600:
            return
        self.platform_back_by = time.monotonic() + raw if raw else None
        logger.info("The platform says it stops for up to %d s", raw)

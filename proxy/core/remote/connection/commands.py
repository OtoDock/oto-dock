"""Commands to a machine and their acks: send one and wait for its ack, begin and forget one,
fire and forget, the abort's ack, the waiters failed when a connection goes, the per-session
event queues, the terminal sessions a machine opens itself, and the install-progress and
step-output listeners."""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

from core import placement
from core.remote import tunnel_state
from core.remote.connection.machine_socket import SatelliteConnection
from core.remote.connection.machines import SatelliteMachinesMixin

logger = logging.getLogger("otodock.satellite")

#: A word to a session on a machine: a Stop (a person's or the platform's,
#: the hard one and the soft one) and a person's answer to a question or a
#: permission. One that could not leave while the machine was away for a
#: moment goes once at its return.
_KEPT_FOR_RETURN = frozenset({"abort", "interrupt_turn", "control_response"})
#: The most of them a machine keeps; past it the oldest goes.
_KEPT_MAX = 64
#: The commands whose answer the platform waits for and that carry a
#: person's start or message: held at a drop for the window and sent once
#: more, with the same id, to a program that runs an id once.
_SENT_AGAIN = frozenset({"start_session", "send_message", "pty_open", "steer_turn", "codex_steer"})
#: The longest ``runs_once`` the platform reads.
_RUNS_ONCE_MAX = 64


def runs_once_of(conn: SatelliteConnection) -> str:
    """The id of the program's process a connection signed in with when the
    program runs a command id once (``capabilities.runs_once``); "" for a
    program that does not say so, or says it in a form not read."""
    value = (conn.capabilities or {}).get("runs_once")
    return value if isinstance(value, str) and 0 < len(value) <= _RUNS_ONCE_MAX else ""


@dataclass
class HeldCommand:
    """A command of ``_SENT_AGAIN`` while its wait runs: the frame as it
    went, the program it went to, its own timeout and when its wait ends,
    and the first drop it met (None until one)."""

    frame: dict
    runs_once: str
    timeout: float
    deadline: float
    first_drop_at: float | None = None


class CommandUnanswered(RuntimeError):
    """A command written to the machine whose answer never came: its wait
    ran out, or a held command's window did. The machine may hold it, so it
    is no refusal."""


class CommandRefused(RuntimeError):
    """A command the machine answered with ``status: error``: ``ack`` is its answer."""

    def __init__(self, message: str, ack: dict) -> None:
        super().__init__(message)
        self.ack = ack


class SatelliteCommandsMixin(SatelliteMachinesMixin):
    """Commands to a machine and their acks; session queues; local sessions; install listeners."""

    def arm_abort_acked(self, machine_id: str, session_id: str) -> None:
        """Reset the abort-ack event before sending an abort (call once per abort)."""
        self._abort_acked_events[(machine_id, session_id)] = asyncio.Event()

    def _signal_abort_acked(self, machine_id: str, session_id: str) -> None:
        ev = self._abort_acked_events.get((machine_id, session_id))
        if ev is not None:
            ev.set()

    async def wait_abort_acked(
        self, machine_id: str, session_id: str, timeout: float = 16.0,
    ) -> bool:
        """Wait for the satellite's `session_aborted` ack. Returns True if it
        arrived, False on timeout (a lost message: the caller proceeds anyway
        after draining). Pops the event.

        Timeout covers the satellite's worst-case graceful kill (≈10s signal
        wait + ≈5s tree-kill) before it sends the ack."""
        ev = self._abort_acked_events.get((machine_id, session_id))
        if ev is None:
            return False
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            self._abort_acked_events.pop((machine_id, session_id), None)

    def register_install_progress(self, command_id: str, cb) -> None:
        """Register a callback for mcp_install_progress events matching
        the given command_id. Called by mcp_sync around send_command.
        """
        self._install_progress_cbs[command_id] = cb

    def unregister_install_progress(self, command_id: str) -> None:
        self._install_progress_cbs.pop(command_id, None)

    def register_step_output(self, command_id: str, cb) -> None:
        """A callback for the ``step_output`` frames of one ``step_run``
        command; ``cb(text)`` may be a coroutine."""
        self._step_output_cbs[command_id] = cb

    def unregister_step_output(self, command_id: str) -> None:
        self._step_output_cbs.pop(command_id, None)

    def get_install_lock(self, machine_id: str) -> asyncio.Lock:
        """Return the per-machine install lock, creating if needed.

        Used by mcp_sync to serialize concurrent sync_mcps invocations from
        multiple warmups on the same satellite.
        """
        lock = self._install_locks.get(machine_id)
        if lock is None:
            lock = asyncio.Lock()
            self._install_locks[machine_id] = lock
        return lock

    def broadcast_fire_and_forget(self, msg: dict) -> int:
        """Queue ``msg`` to every connected machine (a copy each). Returns how
        many were queued. Never waits and never raises."""
        sent = 0
        for conn in list(self._connections.values()):
            try:
                conn.enqueue_send_nowait(dict(msg))
                sent += 1
            except Exception:  # noqa: BLE001  # one machine's queue must not stop the broadcast
                logger.debug("broadcast to %s failed", conn.machine_id[:8], exc_info=True)
        return sent

    def _reject_connection_waiters(self, conn: SatelliteConnection, why: str) -> None:
        """Fail every ack and pull waiting on ``conn`` and its bulk credit
        (a replaced connection), but a command held for the machine's return
        (``_hold_or_fail``). A pull that already holds every byte is left to
        its waiter, which commits it."""
        for cid, entry in list(self._pending_acks.items()):
            if entry[2] is conn:
                self._hold_or_fail(cid, entry, why)
        for rid, st in list(self._pending_pulls.items()):
            if st.conn is not conn or st.future.done():
                continue
            self._pending_pulls.pop(rid, None)
            self._cleanup_pull_stream(st)
            st.future.set_exception(RuntimeError(why))
        credit = getattr(conn, "bulk_credit", None)
        if credit is not None:
            credit.fail_all(why)

    async def send_command(
        self,
        machine_id: str,
        msg: dict,
        *,
        timeout: float = 30.0,
        command_id: str | None = None,
    ) -> dict:
        """Send a command to a satellite and wait for its ack.

        Returns the ack message dict. Raises RuntimeError on timeout or error.

        ``command_id`` lets the caller pre-generate the id so it can correlate
        late-arriving session events (specifically ``turn_ended``) back to the
        originating command. When omitted a fresh UUID is generated.
        """
        conn = self._connections.get(machine_id)
        if not conn:
            raise RuntimeError(f"Satellite {placement.log_id(machine_id)} not connected")

        if command_id is None:
            command_id = str(uuid.uuid4())
        msg["command_id"] = command_id

        # Create ack future keyed by (machine_id, future) so deregister can
        # cancel them en masse on disconnect.
        future: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending_acks[command_id] = (machine_id, future, conn)
        # A paged manifest's pages end with the wait, however it ends.
        future.add_done_callback(lambda _f, _cid=command_id: self._manifest_pages.pop(_cid, None))  # type: ignore[misc]  # mypy infers no type for a lambda with a default argument
        runs_once = runs_once_of(conn) if msg.get("type") in _SENT_AGAIN else ""
        held = None
        if runs_once:
            held = HeldCommand(dict(msg), runs_once, timeout, time.monotonic() + timeout)
            self._again[command_id] = held

        try:
            # Enqueue rather than ws.send_text(). The writer task does the
            # actual send. If the WS is dead, the writer triggers deregister
            # which rejects this future with RuntimeError immediately —
            # caller wakes up without waiting for the timeout.
            await conn.enqueue_send(msg)
            if held is None:
                ack = await asyncio.wait_for(future, timeout=timeout)
            else:
                ack = await self._held_ack(machine_id, command_id, future, held)
            if ack.get("status") == "error":
                if ack.get("reason") == "machine_memory":
                    # The machine's own last check (0.5.177): its sentence alone.
                    raise RuntimeError(str(ack.get("error") or "This computer is low on memory."))
                if ack.get("reason") == "unmounted":
                    # A folder there is on a disk that is not connected: the
                    # sentence names the folder the machine named, on that
                    # machine by its name, for the chat.
                    from core.remote.sync import merge
                    from services.remote import machine_away
                    raise CommandRefused(
                        merge.start_refused(str(ack.get("folder") or ""), machine_away.label_inside(conn.name)), ack)
                if ack.get("reason") == "exit_silent":
                    # A start the machine refused before anything ran: OtoDock's
                    # exit there took no connection, also after its heal.
                    from core.events import turn_ending
                    from services.remote import machine_away
                    raise CommandRefused(turn_ending.program_silent(machine_away.label_inside(conn.name)), ack)
                raise CommandRefused(
                    f"Satellite command error: {ack.get('error', 'unknown')}", ack,
                )
            return ack
        except asyncio.TimeoutError as exc:
            raise CommandUnanswered(
                f"Satellite {placement.log_id(machine_id)} command timeout ({timeout}s)"
            ) from exc
        finally:
            self._pending_acks.pop(command_id, None)
            self._manifest_pages.pop(command_id, None)
            self._again.pop(command_id, None)
            if not future.done():
                future.cancel()

    async def _held_ack(self, machine_id: str, command_id: str, future: asyncio.Future,
                        held: HeldCommand) -> dict:
        """The wait of a command that may be sent again: it ends at its
        deadline, which each send moves to that time plus its timeout, and
        while it is held at most at the window from its first drop, with
        "not connected"."""
        while True:
            entry = self._pending_acks.get(command_id)
            away = entry is not None and entry[2] is None
            end = held.deadline
            if away and held.first_drop_at is not None:
                end = min(end, self._window_end(held.first_drop_at))
            left = end - time.monotonic()
            if left <= 0:
                if away:
                    raise CommandUnanswered(f"Satellite {placement.log_id(machine_id)} not connected")
                raise asyncio.TimeoutError
            try:
                return await asyncio.wait_for(asyncio.shield(future), left)
            except asyncio.TimeoutError:
                continue

    def _hold_or_fail(self, command_id: str, entry: tuple, why: str) -> None:
        """A wait whose connection went: a command of ``_SENT_AGAIN`` to a
        program that runs an id once stays, with no connection, while the
        window from its first drop stands (``_send_held_again`` sends it at
        the return). Every other wait fails with ``why``, and a held one past
        its window as a machine that is not connected."""
        machine_id, future, _conn = entry
        held = self._again.get(command_id)
        lapsed = False
        if held is not None and not future.done():
            if held.first_drop_at is None:
                held.first_drop_at = time.monotonic()
            if time.monotonic() < self._window_end(held.first_drop_at):
                self._pending_acks[command_id] = (machine_id, future, None)
                return
            why, lapsed = f"Satellite {placement.log_id(machine_id)} not connected", True
        self._pending_acks.pop(command_id, None)
        self._manifest_pages.pop(command_id, None)
        if not future.done():
            # A held command was written: past its window it is unanswered.
            future.set_exception(CommandUnanswered(why) if lapsed else RuntimeError(why))

    def holds_commands(self, machine_id: str) -> bool:
        """A command waits for this machine's return."""
        return any(entry[0] == machine_id and entry[2] is None and cid in self._again
                   for cid, entry in self._pending_acks.items())

    def fail_held_commands(self, machine_id: str) -> int:
        """The machine's window ended with commands held for it: each fails
        as a machine that is not connected, unanswered (it was written)."""
        failed = 0
        for cid, entry in list(self._pending_acks.items()):
            if entry[0] == machine_id and entry[2] is None and cid in self._again:
                self._pending_acks.pop(cid, None)
                if not entry[1].done():
                    entry[1].set_exception(CommandUnanswered(f"Satellite {placement.log_id(machine_id)} not connected"))
                    failed += 1
        return failed

    async def _send_held_again(self, machine_id: str, conn: SatelliteConnection) -> None:
        """A sign-in on ``conn``: the sign-in's catch-up first (a start's
        accounts reach the machine before the start), then the commands held
        for the machine, while ``conn`` is still its connection. Those that
        went to this very process go once more on ``conn`` in their order,
        with the same id and their wait restarted; the others fail as a
        machine that is not connected. A task that finds another connection
        in place leaves them to that connection's task."""
        from services.engines import token_fanout
        try:
            await token_fanout.machine_signed_in(machine_id)
        except Exception:
            logger.exception("Satellite %s: the sign-in's catch-up failed", placement.log_id(machine_id))
        if self._connections.get(machine_id) is not conn:
            return
        runs_once = runs_once_of(conn)
        now = time.monotonic()
        sent = failed = 0
        for cid, entry in list(self._pending_acks.items()):
            held = self._again.get(cid)
            if entry[0] != machine_id or entry[2] is not None or held is None or entry[1].done():
                continue
            if (runs_once and held.runs_once == runs_once and held.first_drop_at is not None
                    and now < self._window_end(held.first_drop_at)):
                self._pending_acks[cid] = (machine_id, entry[1], conn)
                held.deadline = now + held.timeout
                conn.enqueue_send_nowait(dict(held.frame))
                sent += 1
            else:
                self._pending_acks.pop(cid, None)
                entry[1].set_exception(CommandUnanswered(f"Satellite {placement.log_id(machine_id)} not connected"))
                failed += 1
        if sent or failed:
            logger.info("Satellite %s: %d held command(s) sent again, %d failed",
                        placement.log_id(machine_id), sent, failed)

    async def begin_command(self, machine_id: str, msg: dict, *,
                            future: asyncio.Future | None = None) -> tuple[str, asyncio.Future]:
        """Send a command and hand its ack back as a future the caller waits
        on at its own pace: a probe that stays outstanding while its caller
        waits in rounds (the resume probe) is sent once, not once per round.
        The future resolves with the ack dict (its ``status`` unjudged) and
        fails with ``RuntimeError`` when the machine drops. The caller ends
        the wait with ``forget_command`` when it gives up. Raises
        ``RuntimeError`` when the machine is not connected. ``future``: the
        caller's own (a ``landing.PushAck`` keeps where its ack was received)."""
        conn = self._connections.get(machine_id)
        if not conn:
            raise RuntimeError(f"Satellite {placement.log_id(machine_id)} not connected")
        command_id = str(uuid.uuid4())
        msg["command_id"] = command_id
        if future is None:
            future = asyncio.get_event_loop().create_future()
        self._pending_acks[command_id] = (machine_id, future, conn)
        future.add_done_callback(lambda _f, _cid=command_id: self._pending_acks.pop(_cid, None))  # type: ignore[misc]  # mypy infers no type for a lambda with a default argument
        try:
            await conn.enqueue_send(msg)
        except BaseException:
            # A frame that never left waits for no ack.
            self._pending_acks.pop(command_id, None)
            if not future.done():
                future.cancel()
            raise
        return command_id, future

    def forget_command(self, command_id: str) -> None:
        """Stop waiting for a ``begin_command`` ack (a late one is dropped)."""
        entry = self._pending_acks.pop(command_id, None)
        if entry is not None and not entry[1].done():
            entry[1].cancel()

    async def send_fire_and_forget(self, machine_id: str, msg: dict) -> None:
        """Send a message without waiting for ack.

        Enqueues on the writer queue. The writer task handles dead-WS
        detection (triggers deregister on send failure), so this method
        doesn't need its own error handling. With the machine not connected
        it is dropped, except a person's Stop or answer, kept for the
        machine's return (``_keep_for_return``).
        """
        conn = self._connections.get(machine_id)
        if conn:
            await conn.enqueue_send(msg)
        elif msg.get("type") in _KEPT_FOR_RETURN:
            self._keep_for_return(machine_id, msg)

    def _keep_for_return(self, machine_id: str, msg: dict) -> None:
        """A person's Stop or answer for a machine away for a moment: it never
        left the platform, so it is safe to send once, and it goes first at
        the machine's return inside its window (``take_kept_for_return``).
        A machine away longer gets nothing."""
        if not self._dropped_within_window(machine_id):
            logger.info("Satellite %s is away: a %s for it is not sent",
                        placement.log_id(machine_id), msg.get("type"))
            return
        kept = self._kept_frames.setdefault(machine_id, [])
        if len(kept) >= _KEPT_MAX:
            logger.warning("Satellite %s: a %s kept for its return is dropped, %d wait",
                           placement.log_id(machine_id), kept[0].get("type"), _KEPT_MAX)
            del kept[0]
        kept.append(dict(msg))

    def take_kept_for_return(self, machine_id: str, conn: SatelliteConnection) -> int:
        """The machine signed in again on ``conn``: what was kept for it goes
        first on the new connection, in its order, when the machine is back
        inside its window, and is dropped otherwise. Called before the drop's
        stamp is cleared. No await: nothing of the sign-in goes before it."""
        kept = self._kept_frames.pop(machine_id, None)
        if not kept:
            return 0
        if not self._dropped_within_window(machine_id):
            logger.info("Satellite %s came back past its window: %d kept frame(s) are not sent",
                        placement.log_id(machine_id), len(kept))
            return 0
        for frame in kept:
            conn.enqueue_send_nowait(frame)
        logger.info("Satellite %s: %d frame(s) kept for its return sent", placement.log_id(machine_id), len(kept))
        return len(kept)

    def drop_kept_past_window(self) -> None:
        """What was kept for a machine whose window ended goes."""
        for machine_id in [m for m in self._kept_frames if not self._dropped_within_window(m)]:
            dropped = self._kept_frames.pop(machine_id)
            logger.info("Satellite %s did not come back in its window: %d kept frame(s) are not sent",
                        placement.log_id(machine_id), len(dropped))

    async def send_local_detach(self, machine_id: str, session_id: str, reason: str = "") -> None:
        """dual-control: ask the satellite to detach the local `otodock`
        terminal from ``session_id`` (the dashboard is taking over) WITHOUT killing
        the PTY. The satellite evicts the local conn, tells the client to exit with
        ``reason``, and confirms back via ``local_session_detached`` (which flips
        ``otodock_attached`` off so the dashboard takes control)."""
        await self.send_fire_and_forget(machine_id, {
            "type": "pty_local_detach",
            "session_id": session_id,
            "reason": reason,
        })

    async def _handle_local_session_open(self, machine_id: str, msg: dict) -> None:
        """otodock-CLI: open a satellite-initiated interactive session and
        reply with the session/chat ids (or a user-facing error reason). Identity
        is re-derived from the machine owner inside ``open_local_session`` — the
        frame's fields (agent/cwd/model) are treated as untrusted input."""
        from core.session import otodock_session
        request_id = msg.get("request_id", "")
        try:
            result = await otodock_session.open_local_session(machine_id, msg)
            await self.send_fire_and_forget(machine_id, {
                "type": "local_session_opened",
                "request_id": request_id,
                "session_id": result["session_id"],
                "chat_id": result["chat_id"],
                # dual-control: True = ATTACH to an already-live PTY (the
                # satellite must already hold it in pty_sessions, else error the
                # client instead of waiting for a pty_open that won't come). False/
                # absent = a fresh spawn whose pty_open is on its way.
                "attach": bool(result.get("attach")),
            })
        except otodock_session.TurnRunning as e:
            # A named answer: a command that waits asks again until
            # ``wait_s`` has passed; an older one prints the reason and stops.
            await self.send_fire_and_forget(machine_id, {
                "type": "local_session_error",
                "request_id": request_id,
                "reason": str(e),
                "code": "turn_running",
                "wait_s": e.wait_s,
            })
        except (otodock_session.OtodockSessionError, tunnel_state.TunnelDown) as e:
            await self.send_fire_and_forget(machine_id, {
                "type": "local_session_error",
                "request_id": request_id,
                "reason": str(e),
            })
        except Exception:
            logger.exception(
                "otodock local_session_open failed (machine=%s)", placement.log_id(machine_id)
            )
            await self.send_fire_and_forget(machine_id, {
                "type": "local_session_error",
                "request_id": request_id,
                "reason": "internal error opening the session",
            })

    async def _handle_local_session_list(self, machine_id: str, msg: dict) -> None:
        """otodock-CLI --resume: reply with the owner's resumable chats (or a
        user-facing error)."""
        from core.session import otodock_session
        request_id = msg.get("request_id", "")
        try:
            result = await otodock_session.list_local_sessions(machine_id, msg)
            await self.send_fire_and_forget(machine_id, {
                "type": "local_session_listed",
                "request_id": request_id,
                "chats": result["chats"],
            })
        except otodock_session.OtodockSessionError as e:
            await self.send_fire_and_forget(machine_id, {
                "type": "local_session_error",
                "request_id": request_id,
                "reason": str(e),
            })
        except Exception:
            logger.exception(
                "otodock local_session_list failed (machine=%s)", placement.log_id(machine_id)
            )
            await self.send_fire_and_forget(machine_id, {
                "type": "local_session_error",
                "request_id": request_id,
                "reason": "internal error listing sessions",
            })

    def create_session_queue(
        self, machine_id: str, session_id: str, execution_path: str,
        *, maxsize: int | None = None,
    ) -> asyncio.Queue:
        """Create an event queue for a remote session.

        ``maxsize`` is raised by the run-recovery adoption path (the replay
        of a retained turn buffer arrives as one burst larger than the
        default cap; session_event dispatch silently drops on full). The
        default is the ENGINE's declared ``runtime.event_queue_depth``: an
        engine whose between-turns events are routed out of band (Codex's
        bg terminals) declares a deeper one, because there a QueueFull drop
        is correctness-bearing (a lost item/completed leaves a badge only the
        0.5.105 drain backstop can clear)."""
        conn = self._connections.get(machine_id)
        if not conn:
            raise RuntimeError(f"Satellite {placement.log_id(machine_id)} not connected")
        if maxsize is None:
            from core.session.session_manager import capabilities_for_path
            maxsize = capabilities_for_path(execution_path).runtime.event_queue_depth
        queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        conn.session_queues[session_id] = queue
        conn.session_execution_paths[session_id] = execution_path
        return queue

    def session_queue(self, machine_id: str, session_id: str) -> asyncio.Queue | None:
        """The event queue the machine's events of the session go to now, None
        for none."""
        conn = self._connections.get(machine_id)
        return conn.session_queues.get(session_id) if conn else None

    def remove_session_queue(self, machine_id: str, session_id: str) -> None:
        """Remove a session's event queue."""
        conn = self._connections.get(machine_id)
        if conn:
            conn.session_queues.pop(session_id, None)
            conn.session_execution_paths.pop(session_id, None)
        # Also drop any grace-held copy (close during grace) so the
        # grace timer can't terminate an already-closed session and a reconnect
        # won't re-adopt it.
        self.drop_grace_session(machine_id, session_id)

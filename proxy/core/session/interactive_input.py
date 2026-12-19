"""What reaches a terminal session's PTY: a person's keys, a submitted prompt with
its deferred Enter and tails, and the cold-start flush with its retries.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from core import host_os
from core.background import spawn
from core.session.interactive_common import (
    _BREADCRUMB_MIN_CHARS,
    _COLD_RETRY_MAX,
    _COLD_RETRY_S,
    _DIALOG_KEYS_RE,
    _DROPPED_TURN_LOOKS,
    _DROPPED_TURN_QUIET_S,
    _DROPPED_TURN_S,
    _HELD_ENTER_RECHECK_S,
    _PICKER_MOVES_RE,
    _SUBMIT_ENTER_DELAY_S,
    _SUBMIT_MAX_S,
    _SUBMIT_SETTLE_S,
    _SUBMIT_WIN_BACKSTOP_S,
    _breadcrumb_text,
)
from core.session.interactive_queue import DASHBOARD_SOURCE, InteractiveQueueMixin
from core.terminal_queries import (
    MOUSE_RE as _MOUSE_RE,
    strip_replies as _strip_terminal_replies,
)
from ws import wire_events as wire

if TYPE_CHECKING:
    from core.remote.remote_pty import RemotePtyProcess

logger = logging.getLogger("otodock.interactive")

# The two kinds of Escape a terminal keeps for a machine that was away.
_ESCAPE_OWED = "owed"
_ESCAPE_UNPROVEN = "unproven"
# A digit picks a terminal question's numbered answer on either engine.
_DIGITS = "0123456789"

# When a submit's tails read the transcript, so the turn it opens is known.
_SUBMIT_TAILS_S: tuple[float, ...] = (1.5, 4.0)


class InteractiveInputMixin(InteractiveQueueMixin):
    # The session state this mixin assigns, declared where it assigns it: the
    # type checker reads an attribute a mixin assigns from the mixin first.
    # Annotations only, no class attributes.
    _cold_flush_attempts: Any
    _dropped_turn_check: Any
    _dropped_turn_looks: Any
    _escape_at: Any
    _cold_flush_ask: Any
    _cold_flush_enter_at: Any
    _cold_flush_heard_after: Any
    _cold_flush_silent: Any
    _cold_flush_stood_down: Any
    _escape_kept: Any
    _returning: Any
    _return_watch: Any
    _escape_back_at: Any
    _escape_looked_at: Any
    _escape_line_looks: Any
    _lines_at: Any
    _cold_flush_pending: Any
    _cold_flush_seed: Any
    _cold_flush_watcher: Any
    _composer_dirty: Any
    _composer_dirty_at: Any
    _answer_key_for: Any
    _mark_under_moves: Any
    _moves_marked_at: Any
    _dirty_at_park: Any
    _engine_caps: Any
    _held_enter_at: Any
    _held_enter_watch: Any
    _pending_seed_digest: Any
    _submit_max_handle: Any
    _submit_park_seq: Any
    _submit_recheck_handle: Any
    _submit_refires: Any
    _submit_settle_handle: Any
    _submit_tail_handles: Any
    _submitted_once: Any

    # -- input / resize (proxy → PTY) ----------------------------------------
    def deliver_dashboard_input(self, data: bytes, composer: bool = False,
                                sender_sub: str = "") -> bool:
        """Dashboard input router. ``composer=True`` marks a discrete chat-box
        send (the FE flags it; raw terminal keystrokes are never flagged):
        while the turn is question-parked, typing it through would land the
        paste in the open picker's notes field and the trailing CR would
        submit the recommended option — so the text is HELD in the server
        prompt queue instead, as a steer carrying the page's own bytes: the
        answer unparks the turn and the drain types it into the running turn
        as the page sent it (a dismissed question: as the next prompt).
        Everything else funnels straight to :meth:`write_input` (answering
        in the TUI keeps working).

        ``sender_sub`` is the user whose socket this input arrived on. Input
        from anyone but the session's controller is DROPPED (:meth:`may_drive`)
        — the identity gate for Shared-only chats. Returns False when the input
        was refused for that reason, so the caller can tell the sender why;
        every other outcome (delivered, queued, buffered) returns True.

        This is the right chokepoint precisely because it is the HUMAN dashboard
        funnel (``pty_input`` + ``pty_attachments``). The gate must not sink to
        ``write_input``, which also carries ``submit_prompt`` — scheduler wakes
        and cold submits legitimately have no human sender.
        """
        if not self.may_drive(sender_sub):
            logger.info(
                "interactive %s: dropped %d input byte(s) from a non-controller",
                self.session_id[:8], len(data),
            )
            return False
        typed_line = bool(data.endswith((b"\r", b"\n")) and (data.rstrip(b"\r\n") or self._composer_dirty))
        if typed_line:
            # A line its person sent (the dashboard's funnel is a person's).
            self.typed_by = sender_sub
        if composer and self.dialog_gate():
            text = data.decode("utf-8", errors="replace")
            if text.startswith("\x1b[200~") and text.endswith("\x1b[201~\r"):
                text = text[6:-7]
            text = text.rstrip("\r\n")
            if text and self.queue_prompt(text, source=DASHBOARD_SOURCE, steer=True, raw=data):
                return True
        if self.write_input(data) and typed_line:
            self._line_went_in()
        return True

    def _answers_its_question(self, typed: bytes) -> bool:
        """Whether ``typed`` answers the terminal's own question about a
        call while the hook's note says one may show (``terminal_ask_since``,
        asks alone: a call the terminal's reviewer judges shows none): the
        engine's answer letter or a digit as the first key since the newest
        ask, Escape, Ctrl-C, or an Enter with nothing typed since. Such a key
        marks no draft. Any other key is a draft as ever, a picker's move
        too: the note lasts to the call's result (on Codex to the reply's
        end), shows no question for a call the engine allowed by itself, and
        an arrow there recalls an earlier message into the box. An Enter
        after the picker's moves alone answers too, and puts back the mark
        the moves covered (``_mark_draft``), as a parked question's Enter
        does: a draft typed before the question is still in the box."""
        from core.session.session_state import terminal_ask_newest, terminal_ask_since
        since = terminal_ask_since(self.session_id)
        if not since:
            return False
        if typed.endswith((b"\r", b"\n")):
            if typed.strip(b"\r\n"):
                return False
            if not (self._composer_dirty and self._composer_dirty_at >= since):
                return True
            if self._composer_dirty_at != self._moves_marked_at:
                return False
            self._composer_dirty, self._composer_dirty_at = self._mark_under_moves
            return True
        if typed in (b"\x1b", b"\x03"):
            return True
        newest = terminal_ask_newest(self.session_id)
        first = self._answer_key_for != newest
        self._answer_key_for = newest
        key = typed.decode("utf-8", errors="replace") if len(typed) == 1 else ""
        return first and bool(key) and (key in _DIGITS or key in self._engine_caps.runtime.question_keys)

    def _mark_draft(self, typed: bytes) -> None:
        """Mark a draft in the TUI's box. A picker's move while the hook's
        note says a question may show keeps the mark it covers (the first of
        a run of moves keeps it), which the Enter that answers the question
        puts back (``_answers_its_question``)."""
        from core.session.session_state import terminal_ask_since
        now = time.monotonic()
        if _PICKER_MOVES_RE.fullmatch(typed) and terminal_ask_since(self.session_id):
            if not (self._composer_dirty and self._composer_dirty_at == self._moves_marked_at):
                self._mark_under_moves = (self._composer_dirty, self._composer_dirty_at)
            self._moves_marked_at = now
        self._composer_dirty, self._composer_dirty_at = True, now

    def _line_went_in(self) -> None:
        """A line a person typed went into the terminal: a result held after
        refusals for its person's own message rides it, as their message on
        the page carries it (``delivery.hand_stored_wakes_to`` with
        ``typed``). A line the terminal kept (one attached through
        ``otodock``) takes nothing."""
        if self.chat_id:
            spawn(self._take_held_wakes(), name="take_held_wakes", owner="interactive_session")

    async def _take_held_wakes(self) -> None:
        from services.scheduler import delivery
        from storage.chat import db_chat_wakes
        from storage.pg import run_db
        if await run_db(db_chat_wakes.refused_waits, self.chat_id):
            await delivery.hand_stored_wakes_to(self, typed=True)

    def write_input(self, data: bytes) -> bool:
        """Write ``data`` to the PTY (or its readiness buffer). False when
        nothing was written: a dead PTY, a local ``otodock`` terminal holding
        the input, or bytes that were all terminal auto-responses."""
        if not self.alive:
            return False
        # dual-control: while a local `otodock` terminal is the active
        # controller (otodock_attached), the dashboard is a DETACHED (evicted)
        # viewer — DROP its input so the two never fight over the one PTY. This is
        # the authoritative server-side gate covering every dashboard write path
        # (pty_input, pty_attachments, and submit_prompt all funnel here). The
        # otodock terminal drives the PTY satellite-side (session.write), never
        # through this proxy method, so it is unaffected.
        if self.otodock_attached:
            return False
        # Drop the mirror xterm's terminal auto-responses FIRST (see
        # core.terminal_queries.TERMINAL_REPLY_RE): they aren't user input,
        # must not reach the PTY, and must not cancel the pending cold-submit
        # Enter (the Windows-remote first-prompt-never-submits bug).
        data = _strip_terminal_replies(data)
        if not data:
            return False
        self._note_activity()
        if _MOUSE_RE.sub(b"", data):
            # The person drives the terminal: an Escape owed is theirs no more.
            self._forget_escape()
        if data == b"\x1b":
            # The Escape key (the person's, or the control bar's button):
            # a Claude Code turn it stops before its first word ends with no
            # line in the transcript (``_check_dropped_turn``).
            self._note_escape()
        # Composer-dirty tracking (injection gate): only the residue that would
        # also cancel the cold submit counts as typing — mouse reports are
        # pointer, not text. A write ENDING with CR/NL is a submit (interior
        # paste newlines don't submit); Ctrl-C empties the composer.
        _typed = _MOUSE_RE.sub(b"", data)
        if _typed and (self._question_parked or self._enter_held_for_an_ask()):
            # While a dialog shows the keys go to it, not to the TUI's input
            # box: its Enter puts the flag back as the park found it (what was
            # typed since went to the dialog) and still tails at once so the
            # answer reopens the turn live; the keys a picker takes leave the
            # flag; other text may be a new draft (the park lags the dialog's
            # close by a tail) and marks it.
            if _typed.endswith((b"\r", b"\n")):
                self._composer_dirty, self._composer_dirty_at = self._dirty_at_park
                self._schedule_submit_tails()
            elif not _DIALOG_KEYS_RE.fullmatch(_typed):
                self._composer_dirty = True
                self._composer_dirty_at = time.monotonic()
        elif _typed and self._answers_its_question(_typed):
            if _typed.endswith((b"\r", b"\n")):
                self._schedule_submit_tails()
        elif _typed:
            if _typed.endswith((b"\r", b"\n")):
                if self._composer_dirty or _typed.strip(b"\r\n"):
                    # The person's own message: a continuation after a
                    # limit never follows it.
                    self.drop_limit_continuation()
                self._composer_dirty = False
                # A terminal-side SUBMIT (Enter in the dashboard xterm): if it
                # starts a turn, the transcript journals the user line within
                # a beat — tail promptly so the turn OPENS live.
                self._schedule_submit_tails()
            elif b"\x03" in _typed:
                self._composer_dirty = False
            else:
                self._mark_draft(_typed)
        if not self._ready:
            # TUI not ready yet — buffer; _mark_ready flushes it. Prevents the
            # first prompt from being sent before the CLI can accept input.
            self._input_buffer.append(data)
            return True
        # Real user input after the cold start → cancel the pending cold-submit
        # Enter (the user is driving now). But mouse-tracking reports (pointer
        # move/click the xterm forwards) are NOT message input — they must reach
        # the TUI yet must not pre-empt the first prompt, so cancel only when
        # something OTHER than mouse bytes remains.
        if (self._submit_settle_handle or self._submit_max_handle
                or self._submit_recheck_handle) and _MOUSE_RE.sub(b"", data):
            # Log the event only — never the input bytes (they can carry message
            # content or pasted secrets).
            logger.info(
                "interactive %s: user input cancels pending cold-submit (%d bytes)",
                self.session_id[:8], len(data),
            )
            self._cancel_deferred_submit()
            # The user is driving — no replay. But the flushed text is not yet
            # a confirmed turn: usually it sits in the composer (their next
            # Enter sends it), yet a TUI dialog can have swallowed it (the
            # resume-from-summary picker field loss) — so breadcrumb it
            # before dropping. Redundancy in the happy case is the accepted
            # cost of never losing a prompt.
            if self._cold_flush_pending:
                self._persist_undelivered_input(self._cold_flush_pending)
            self._clear_cold_flush()
        self._emit_to_pty(data)
        return True

    def interrupt_turn(self) -> bool:
        """Dashboard Stop on an interactive chat: press ESC in the TUI — the
        native stop-generation key in both CLIs. Gated on an OPEN turn (a
        stray ESC on an idle TUI clears the composer / opens codex's
        backtrack picker) and on dashboard control (an attached otodock
        terminal owns its own keys — its viewer is evicted anyway). Returns
        True when the ESC was actually sent; the turn state then closes via
        the transcript interrupt markers, never from this call. On a machine
        that is away it types nothing: the session owes that turn one Escape
        (``escape_back``), and this answers False."""
        if not self.alive or self.otodock_attached or not self._turn_open:
            return False
        if self._machine_away():
            if not self._escape_kept:
                # (one typed before the drop stays unproven: it is not judged yet)
                self._escape_kept = _ESCAPE_OWED
            logger.info("interactive %s: dashboard abort while the machine is away: the Escape is %s",
                        self.session_id[:8], self._escape_kept)
            return False
        self._forget_escape()
        self._note_activity()
        self._emit_to_pty(b"\x1b")
        self._note_escape()
        logger.info("interactive %s: dashboard abort sent ESC", self.session_id[:8])
        return True

    # -- a turn the engine dropped ---------------------------------------------
    def _note_escape(self) -> None:
        """An Escape reached the engine: look again in ``_DROPPED_TURN_S``
        whether a turn went on. The turn may not be open yet: the transcript
        journals the person's line a moment after the engine took it."""
        self._escape_at = time.monotonic()
        self._dropped_turn_looks = 0
        if self._dropped_turn_check is not None:
            self._dropped_turn_check.cancel()
        self._dropped_turn_check = self._loop.call_later(_DROPPED_TURN_S, self._check_dropped_turn)

    def _check_dropped_turn(self) -> None:
        """Claude Code stops a turn on an Escape that comes before the
        model's first word without a line in its transcript (a later one
        writes its interrupt line, which closes the turn), and puts the text
        back in its input box. So a turn still open after the Escape, with no
        hook of the session since and no terminal output for
        ``_DROPPED_TURN_QUIET_S`` (a request in flight keeps the spinner
        moving), has ended: close it once, and hold the platform's own
        prompts while the input box holds that text (the composer flag, which
        the person's next Enter or Ctrl-C clears). Nothing is typed again: an
        Escape is someone's choice."""
        self._dropped_turn_check = None
        if not self.alive or self._closing or self._closed:
            return
        if not self._turn_open:
            # Not opened yet, or no turn at all (an Escape in an idle input
            # box): look a few times more, then let it be.
            self._dropped_turn_looks += 1
            if self._dropped_turn_looks < _DROPPED_TURN_LOOKS:
                self._dropped_turn_check = self._loop.call_later(
                    _DROPPED_TURN_S, self._check_dropped_turn)
            return
        from core.session.session_state import get_hook_activity
        if get_hook_activity(self.session_id) >= self._escape_at:
            return
        if self._dropped_turn_waits_for_machine():
            return
        if self.quiet_seconds < _DROPPED_TURN_QUIET_S:
            return
        self._close_dropped_turn()

    def _close_dropped_turn(self) -> None:
        logger.info("interactive %s: the turn ended with no answer after an Escape",
                    self.session_id[:8])
        self._composer_dirty = True
        self._composer_dirty_at = time.monotonic()
        self._set_turn_open(False)
        self._note_dropped_turn()

    def _dropped_turn_waits_for_machine(self) -> bool:
        """The terminal's machine at the dropped-turn look: away, the Escape
        may or may not have reached it, so it is kept as unproven and nothing
        is closed that cannot be proven (judged again at the return), an owed
        one included; silent since the Escape, the look comes again later."""
        from core.remote.satellite_connection import get_connection_manager
        from services.remote import remote_status
        cm = get_connection_manager()
        if cm.is_pty_in_grace(self.target):
            self._escape_kept = _ESCAPE_UNPROVEN
            return True
        conn = cm.get_connection(self.target)
        if conn is None:
            return False
        _state, age = remote_status.machine_state(conn)
        if time.monotonic() - age >= self._escape_at:
            return False
        self._dropped_turn_check = self._loop.call_later(_DROPPED_TURN_S, self._check_dropped_turn)
        return True

    # -- a Stop kept for a machine that was away -------------------------------
    @property
    def escape_kept(self) -> bool:
        """An Escape the session keeps for the turn: owed (the Stop came while
        the machine was away, nothing was typed) or unproven (typed a moment
        before the machine went away)."""
        return bool(self._escape_kept)

    def _machine_away(self) -> bool:
        from core.remote.satellite_connection import get_connection_manager
        return get_connection_manager().is_pty_in_grace(self.target)

    @property
    def waits_for_machine(self) -> bool:
        """The terminal's computer is away, or came back and its lines sent
        again are not read yet (``escape_back``'s look): nothing is typed
        into it. A person's message waits in the chat's queue, the
        platform's prompts at the gate (``machine_away``), a stored wake in
        the store."""
        return bool(self._returning or self._machine_away())

    def _forget_escape(self) -> None:
        """The Escape kept is forgotten: its turn closed, the person typed, a
        Stop was typed live, or the terminal ends. The return's look goes on."""
        self._escape_kept = ""

    def escape_back(self) -> None:
        """The terminal was taken back: what waits for its computer goes in
        a retry from now, once a frame of the new link came, so the lines the
        machine sends again are read first (``_judge_return``). Its own timer,
        which only its pass and the terminal's close end."""
        if not self.alive:
            return
        if self._return_watch is not None:
            self._return_watch.cancel()
        self._returning = True
        self._escape_back_at = self._escape_looked_at = time.monotonic()
        self._escape_line_looks = 0
        self._return_watch = self._loop.call_later(_COLD_RETRY_S, self._judge_return)

    def _judge_return(self) -> None:
        """The return's look, once the lines sent again were read: it looks
        again a retry later while the machine is away or silent since the
        return, and once more at most while lines of the terminal were read
        since the last look. Then it passes: a kept Escape is judged first,
        then what waited for the computer goes in, in a ``finally``, so a
        look that raises never leaves the terminal holding everything."""
        self._return_watch = None
        if not self.alive or self._closing or self._closed:
            self._returning = False
            return
        from core.remote.satellite_connection import get_connection_manager
        from services.remote import remote_status
        cm = get_connection_manager()
        conn = None if cm.is_pty_in_grace(self.target) else cm.get_connection(self.target)
        heard = time.monotonic() - remote_status.machine_state(conn)[1] if conn is not None else 0.0
        lines_since = self._lines_at > self._escape_looked_at
        self._escape_looked_at = time.monotonic()
        if conn is None or heard < self._escape_back_at or (lines_since and self._escape_line_looks < 1):
            if conn is not None and heard >= self._escape_back_at:
                self._escape_line_looks += 1
            self._return_watch = self._loop.call_later(_COLD_RETRY_S, self._judge_return)
            return
        try:
            self._judge_escape()
        finally:
            self._returning = False
            self._after_the_return()

    def _judge_escape(self) -> None:
        """The Escape kept, at the return's pass: with its turn still open an
        owed Escape is typed once; an unproven one goes back to the
        dropped-turn rule, counted from the return: a quiet terminal with no
        hook since dropped the turn (its card, nothing typed), one that still
        writes gets it. With the turn closed it is forgotten."""
        if not self._escape_kept:
            return
        if not self._turn_open:
            self._forget_escape()
            return
        kind, self._escape_kept = self._escape_kept, ""
        if kind == _ESCAPE_UNPROVEN:
            from core.session.session_state import get_hook_activity
            if (get_hook_activity(self.session_id) < self._escape_back_at
                    and self.quiet_seconds >= _DROPPED_TURN_QUIET_S):
                self._close_dropped_turn()
                return
        self._note_activity()
        self._emit_to_pty(b"\x1b")
        self._note_escape()
        logger.info("interactive %s: the Escape kept since the machine was away is typed (%s)",
                    self.session_id[:8], kind)

    def _after_the_return(self) -> None:
        """What waited for the computer goes in, the kept Escape first: the
        platform's prompts held at the gate, the person's messages waiting in
        the chat's queue (armed, as the machine's resume pass arms it), and
        the wakes stored meanwhile."""
        spawn(self._try_drain_prompt_queue(), name="try_drain_prompt_queue", owner="interactive_session")
        if not self.chat_id:
            return
        from core.events import input_queue
        input_queue.clear_waiting(self.chat_id)
        input_queue.arm(self.chat_id)
        spawn(self._hand_stored_wakes(), name="hand_stored_wakes", owner="interactive_session")

    async def _hand_stored_wakes(self) -> None:
        from services.scheduler import delivery
        await delivery.hand_stored_wakes_to(self)

    def _note_dropped_turn(self) -> None:
        """The card of a turn the engine dropped, written on the chat's lane
        and sent to its viewers: the person sees why it ended with no answer
        and where their text went (``SystemEvent``'s words)."""
        if not self.chat_id:
            return
        import functools
        import json

        from core.events import chat_writer
        from core.session.session_state import broadcast_chat_frame
        from storage import database as task_store
        block = {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_TURN_DROPPED}
        chat_writer.submit(self.chat_id, functools.partial(
            task_store.add_chat_message, self.chat_id, "event", "",
            event_type=wire.SYSTEM, event_data=json.dumps(block)), label="turn_dropped")
        broadcast_chat_frame(self.chat_id, {**block, "chat_id": self.chat_id})

    def submit_prompt(self, text: str, *, settle: bool = False, typed: bool = False) -> bool:
        """Deliver a COMPLETE prompt to the TUI and submit it. False when the
        bytes went nowhere (the PTY gone, a local terminal holding the input):
        the caller's note of the typed text comes back then.

        Single-line text is a plain line-submit (text + CR). MULTI-LINE text (a
        multi-line task prompt) is sent as a **bracketed paste** (``ESC[200~ …
        ESC[201~``) so the TUI inserts it verbatim instead of submitting at the
        first newline, then a trailing CR submits (mirrors the frontend's
        multi-line interactive send). The CR rides the readiness gate + the single
        deferred Enter like any cold prompt, so it lands even before the TUI is
        ready.

        ``settle=True`` (server-injected prompts — delegate wakes, queued
        follow-ups): a large bracketed paste can still be ingesting when the
        warm fixed-gap Enter lands — the TUI swallows it and the text sits in
        the composer unsent. Route the trailing Enter through the cold-submit
        settle machinery instead (echo-quiet + max backstop). Guards mirror
        ``write_input`` (dual-control drop, readiness buffering) minus the
        composer-dirty tracking — this is not user typing, and it must not
        cancel its own pending Enter the way real user input would.

        The platform's text is fenced (``start_context.fence_turn``): only
        the platform's start block carries the start's tag. ``typed``: a
        person's own words (their first message), which stay as typed."""
        if typed:
            self.typed_by = self.user_sub or ""
        else:
            from core.session.start_context import fence_turn
            text = fence_turn(text)
        raw = text.encode("utf-8")
        if b"\n" in raw or b"\r" in raw:
            data = b"\x1b[200~" + raw.replace(b"\r\n", b"\n") + b"\x1b[201~\r"
        else:
            data = raw + b"\r"
        if not settle:
            return self.write_input(data)
        if not self.alive or self.otodock_attached:
            return False
        self._note_activity()
        if not self._ready:
            self._input_buffer.append(data)
            return True
        self._emit_to_pty(data, deferred_submit=True)
        return True

    def _emit_to_pty(self, data: bytes, deferred_submit: bool = False) -> None:
        """Write to the PTY, ensuring a line-submit actually submits.

        A line-submit (text + a trailing newline, e.g. ChatInput's "text\\r" or
        the flushed first prompt) is written as the text, then Enter SEPARATELY —
        one combined write often lands in the TUI's input box without submitting.
        A bare Enter / single keystroke (live typing) is written as-is.

        ``deferred_submit`` (the cold first-prompt flush): ALWAYS arm the Enter
        (settle path) regardless of the buffer's trailing byte. A viewer's
        just-attached xterm can append terminal-response bytes AFTER the prompt's
        ``\\r``, so for a WATCHED chat the trailing byte is no longer ``\\r`` and the
        generic newline test below would miss it — the prompt then sits unsent. The
        freshly-rendered TUI may not have ingested the text yet, so the single armed
        Enter waits for the echo to settle (_SUBMIT_SETTLE_S) before firing."""
        if not self.alive:
            return
        is_submit = deferred_submit or (len(data) > 1 and data[-1:] in (b"\r", b"\n"))
        # DB-fallback resume: prepend the restored-history digest right before
        # the FIRST submission, as its own bracketed paste, so it lands as composer
        # content (NOT N separate submits) ahead of the user's prompt → one combined
        # turn. Independent of how the prompt was delivered (a pty_input paste for
        # Claude, submit_prompt for Codex). The tailers strip the digest from the
        # persisted user message.
        if is_submit and not self._submitted_once and self._pending_seed_digest:
            digest = self._pending_seed_digest
            self._pending_seed_digest = ""
            cast("RemotePtyProcess", self.pty).write(
                b"\x1b[200~"
                + digest.encode("utf-8").replace(b"\r\n", b"\n")
                + b"\n\n\x1b[201~"
            )
        if deferred_submit:
            body = data.rstrip(b"\r\n")
            if body:
                cast("RemotePtyProcess", self.pty).write(body)
            self._submitted_once = True
            self._arm_deferred_submit()
            return
        if len(data) > 1 and data[-1:] in (b"\r", b"\n"):
            body = data.rstrip(b"\r\n")
            if body:
                cast("RemotePtyProcess", self.pty).write(body)
            # FIRST live line-submit uses the settle path (the TUI may not have
            # ingested the text yet); warm submits after use the fast fixed gap.
            if not self._submitted_once:
                self._arm_deferred_submit()
            else:
                self._loop.call_later(_SUBMIT_ENTER_DELAY_S, self._warm_enter, self._park_seq)
                self._schedule_submit_tails()
            self._submitted_once = True
        else:
            cast("RemotePtyProcess", self.pty).write(data)

    def _warm_enter(self, park_seq: int) -> None:
        """The warm line-submit's Enter, a fixed gap after its text."""
        if self.alive and not self._enter_lands_in_a_dialog(park_seq):
            cast("RemotePtyProcess", self.pty).write(b"\r")

    def _enter_lands_in_a_dialog(self, park_seq: int) -> bool:
        """Whether this Enter would answer a dialog instead of submitting its
        text: a park began after the text (the park count moved since
        ``park_seq``), or the terminal asks the person about a call
        (``dialog_gate``), whose highlighted option the Enter would choose.
        It is held: the text stays in the TUI's input box, the composer is
        marked dirty (so no prompt lands on it), and the dialog's end presses
        the Enter when nothing was typed since (``_press_held_enter``)."""
        new_park = self._question_parked and self._park_seq != park_seq
        asks = not new_park and self.dialog_gate() == "terminal_asks"
        if not (new_park or asks):
            return False
        now = time.monotonic()
        self._held_enter_at = now
        self._composer_dirty, self._composer_dirty_at = True, now
        self._dirty_at_park = (True, now)
        if asks:
            self._watch_held_enter()
        logger.info("interactive %s: Enter held: %s", self.session_id[:8],
                    "the terminal asks about a call" if asks
                    else "a dialog opened after its text")
        return True

    def _enter_held_for_an_ask(self) -> bool:
        """An Enter waits while the terminal asks: the person's keys go to the
        question, as a card's do while the turn is parked on it."""
        return self._held_enter_at is not None and self.dialog_gate() == "terminal_asks"

    def _press_held_enter(self) -> None:
        """The dialog that held an Enter ended: the Enter goes in when nothing
        was typed since, and waits while another dialog holds it. A line the
        person typed since, or a session that ended, drops it."""
        if self._held_enter_at is None:
            return
        if self.dialog_gate() is not None:
            self._watch_held_enter()
            return
        held, self._held_enter_at = self._held_enter_at, None
        if (self.alive and not self.otodock_attached
                and self._composer_dirty and self._composer_dirty_at == held):
            cast("RemotePtyProcess", self.pty).write(b"\r")
            self._composer_dirty = False
            self._schedule_submit_tails()
            logger.info("interactive %s: pressed the Enter held for a dialog",
                        self.session_id[:8])

    def _watch_held_enter(self) -> None:
        if self._held_enter_watch is None and not (self._closing or self._closed):
            self._held_enter_watch = self._loop.call_later(
                _HELD_ENTER_RECHECK_S, self._recheck_held_enter)

    def _recheck_held_enter(self) -> None:
        self._held_enter_watch = None
        if not (self._closing or self._closed):
            self._press_held_enter()

    def _schedule_submit_tails(self) -> None:
        """A prompt was just SUBMITTED to the TUI (terminal Enter, dashboard
        line-submit, injected prompt, or the deferred cold Enter): tail the
        transcript shortly after, so the turn OPENS (sidebar pulsing dot +
        stop button) the moment the CLI journals the user line. The
        post-output debounce can never do this — the TUI spinner redraws
        continuously during generation, starving it until the turn ends.
        Two one-shots tolerate a slow first journal write; the tailer's line
        cursor makes re-runs idempotent."""
        if self._closed or not self._ready or not self.chat_id:
            return
        for h in self._submit_tail_handles:
            with contextlib.suppress(Exception):
                h.cancel()
        self._submit_tail_handles = [
            self._loop.call_later(delay, self._run_submit_tail)
            for delay in _SUBMIT_TAILS_S
        ]
        # Read by ``submit_settling``: a second past the later tail.
        self._submit_settle_until = time.monotonic() + _SUBMIT_TAILS_S[-1] + 1.0

    def _arm_deferred_submit(self) -> None:
        """Arm the cold-first-prompt Enter.

        Fires the FIRST Enter when the echo goes quiet for _SUBMIT_SETTLE_S (re-armed
        on each output by _fanout_output, so a still-rendering / MCP-warming TUI
        keeps it from firing early), or at _SUBMIT_MAX_S as a backstop. After that,
        :meth:`_fire_submit` then schedules ONE backstop Enter for Windows-remote
        Claude only."""
        self._cancel_deferred_submit()
        self._submit_refires = 0
        self._submit_park_seq = self._park_seq
        self._submit_settle_handle = self._loop.call_later(_SUBMIT_SETTLE_S, self._fire_submit)
        self._submit_max_handle = self._loop.call_later(_SUBMIT_MAX_S, self._fire_submit)

    def _fire_submit(self) -> None:
        self._cancel_deferred_submit()
        if not self.alive or self._enter_lands_in_a_dialog(self._submit_park_seq):
            return
        cast("RemotePtyProcess", self.pty).write(b"\r")
        self._schedule_submit_tails()  # the turn starts NOW — open it live
        logger.info(
            "interactive %s: cold-submit Enter fired (try %d)",
            self.session_id[:8], self._submit_refires + 1,
        )
        # A COLD flush (readiness-buffered first prompt) gets a confirmation
        # watcher: if the transcript never journals the user line, this Enter
        # was swallowed and the flush must be replayed.
        if self._cold_flush_pending:
            self._arm_cold_flush_watch()
        # WINDOWS-remote, and only a TUI that declares it (Claude's Ink): the
        # ConPTY render race can swallow this single post-settle Enter (it lands
        # first-try local + Linux-remote). Fire ONE more Enter
        # _SUBMIT_WIN_BACKSTOP_S later — by then the TUI is idle. 2 Enters
        # total: an extra Enter on an already-submitted/empty composer is a no-op;
        # the narrow accepted risk is a native menu shown within the gap (it'd select
        # an option). Codex / Linux-remote / local: no backstop (single Enter works).
        _row = host_os.of(self.remote_os)
        if (self._submit_refires == 0
                and self._engine_caps.runtime.interactive_submit_backstop
                and _row is not None and _row.conpty):
            self._submit_refires = 1
            self._submit_recheck_handle = self._loop.call_later(
                _SUBMIT_WIN_BACKSTOP_S, self._fire_submit,
            )

    def _cancel_deferred_submit(self) -> None:
        for h in (self._submit_settle_handle, self._submit_max_handle,
                  self._submit_recheck_handle):
            if h is not None:
                h.cancel()
        self._submit_settle_handle = self._submit_max_handle = None
        self._submit_recheck_handle = None

    # -- cold-flush confirm-and-retry ------------------------------------------
    def _arm_cold_flush_watch(self) -> None:
        """From an Enter, or from the return of the terminal's machine."""
        self._cancel_cold_flush_timers()
        # The reference is the FIRST Enter of this flush: a retry or the
        # Windows backstop Enter must not move it past a hook stamp that
        # already proved the first Enter was accepted.
        now = time.monotonic()
        if self._cold_flush_enter_at <= 0:
            self._cold_flush_enter_at = now
        self._cold_flush_silent = self._cold_flush_stood_down = False
        # The line of a prompt that landed is here by the later submit tail:
        # only a machine heard from after that says it was swallowed, and a
        # quiet one is asked then, so the look need not wait for its heartbeat.
        self._cold_flush_heard_after = now + _SUBMIT_TAILS_S[-1]
        self._cold_flush_ask = self._loop.call_later(
            _SUBMIT_TAILS_S[-1], self._ask_cold_flush_machine,
        )
        self._cold_flush_watcher = self._loop.call_later(
            _COLD_RETRY_S, self._check_cold_flush,
        )

    def _ask_cold_flush_machine(self) -> None:
        """Ask the terminal's machine for any frame: what its answer says is not
        read (it knows headless sessions alone), that it came is. A machine
        with no connection is not asked, a frozen one answers once it runs."""
        from core.remote.satellite_connection import get_connection_manager
        self._cold_flush_ask = None
        spawn(get_connection_manager().send_fire_and_forget(self.target, {
            "type": "check_session_process", "session_id": self.session_id,
        }), name="cold_flush_ask", owner="interactive_session")

    def _cold_flush_confirmed_by_hooks(self) -> bool:
        """True when a hook of THIS session fired after the cold Enter — the
        CLI is running a turn, so the prompt was accepted even if the
        transcript has not shown the user line (yet, or at all)."""
        if self._cold_flush_enter_at <= 0:
            return False
        from core.session.session_state import get_hook_activity
        return get_hook_activity(self.session_id) >= self._cold_flush_enter_at

    def _check_cold_flush(self) -> None:
        """The cold Enter fired _COLD_RETRY_S ago. If the transcript never
        confirmed the turn (journaled user line → ``_turn_open``), the flush was
        swallowed by a still-booting composer — replay it. Bounded; stands down
        the moment the turn opens (:meth:`_set_turn_open`) or the user starts
        driving (``write_input`` clears the pending flush on real input).

        A second confirmation source: hook activity. A PreToolUse / Stop /
        SubagentStop hook stamped after the Enter proves the turn is running,
        so the flush is done even when no transcript line has arrived — a
        late satellite forward, or no transcript at all (a CLI that inherited
        ``CLAUDE_CODE_CHILD_SESSION`` journals nothing). Re-emitting there
        would paste the prompt into the open question dialog, answer it with
        the Enter, and leave a false undelivered-input breadcrumb."""
        self._cold_flush_watcher = None
        if (not self._cold_flush_pending or self._turn_open
                or not self.alive or self._closing or self._closed):
            return
        if self._cold_flush_confirmed_by_hooks():
            logger.info(
                "interactive %s: cold first prompt confirmed by hook activity "
                "— retry stands down", self.session_id[:8],
            )
            self._clear_cold_flush()
            return
        self._cold_flush_stood_down = self._cold_flush_waits_for_machine()
        if self._cold_flush_stood_down:
            return
        if self._cold_flush_attempts >= _COLD_RETRY_MAX:
            logger.warning(
                "interactive %s: cold first prompt unconfirmed after %d "
                "attempt(s) — giving up (the user must resend)",
                self.session_id[:8], self._cold_flush_attempts + 1,
            )
            # Definitive loss (no turn ever opened with this text) — leave
            # the recovery breadcrumb before dropping the bytes.
            self._persist_undelivered_input(self._cold_flush_pending)
            self._cold_flush_pending = b""
            self._cold_flush_seed = ""
            return
        self._cold_flush_attempts += 1
        logger.info(
            "interactive %s: cold first prompt unconfirmed — re-emitting "
            "(retry %d/%d)",
            self.session_id[:8], self._cold_flush_attempts, _COLD_RETRY_MAX,
        )
        # Replay the ORIGINAL flush shape: restore the seed digest and the
        # first-submission flag so _emit_to_pty pastes seed + body + arms the
        # deferred Enter exactly like the swallowed attempt did. Synchronous
        # within this callback — nothing can interleave before the emit.
        if self._cold_flush_seed:
            self._pending_seed_digest = self._cold_flush_seed
        self._submitted_once = False
        self._emit_to_pty(self._cold_flush_pending, deferred_submit=True)

    def _cold_flush_waits_for_machine(self) -> bool:
        """The terminal's machine is away, or nothing came from it since the
        line of the last Enter was due, or since its return (a frozen machine
        whose socket is still open; it may have sent the Enter's redraw before
        it froze): the watch types nothing, since what it typed would land
        twice when the machine wakes, and writes no undelivered row. Away, the
        terminal's re-adoption arms it again (``cold_flush_back``); silent, it
        looks again a retry later, and once more after the machine was heard
        again: its first frame comes before the line the engine still has to
        write. No try is counted. A terminal that ends while its watch waits
        so says its prompt undelivered (``_close_held``)."""
        from core.remote.satellite_connection import get_connection_manager
        from services.remote import remote_status
        cm = get_connection_manager()
        if cm.is_pty_in_grace(self.target):
            return True
        conn = cm.get_connection(self.target)
        if conn is None:
            return False
        _state, age = remote_status.machine_state(conn)
        was_silent = self._cold_flush_silent
        self._cold_flush_silent = time.monotonic() - age < self._cold_flush_heard_after
        if not self._cold_flush_silent and not was_silent:
            return False
        if not was_silent:
            logger.info(
                "interactive %s: cold first prompt unconfirmed and its machine "
                "silent for %.0f s — waiting for it, nothing typed",
                self.session_id[:8], age,
            )
        self._cold_flush_watcher = self._loop.call_later(_COLD_RETRY_S, self._check_cold_flush)
        return True

    def cold_flush_back(self) -> None:
        """The terminal's machine came back and the terminal was taken back
        (``satellite_grace._reconcile_ptys``): a first prompt still unconfirmed
        is judged as after an Enter typed now. The lines the machine sends
        again come first and open the turn when it ran."""
        if self._cold_flush_pending and not self._turn_open and self.alive:
            self._arm_cold_flush_watch()

    def _clear_cold_flush(self) -> None:
        self._cold_flush_pending = b""
        self._cold_flush_seed = ""
        self._cold_flush_enter_at = 0.0
        self._cold_flush_heard_after = 0.0
        self._cold_flush_silent = self._cold_flush_stood_down = False
        self._cancel_cold_flush_timers()

    def _cancel_cold_flush_timers(self) -> None:
        for h in (self._cold_flush_ask, self._cold_flush_watcher):
            if h is not None:
                h.cancel()
        self._cold_flush_ask = self._cold_flush_watcher = None

    def _persist_undelivered_input(self, raw: bytes, *, whole: bool = False) -> asyncio.Task | None:
        """Persist an abandoned cold flush into the chat as a recovery
        breadcrumb (system event ``undelivered_input``).

        A cold flush that never became a confirmed turn is otherwise GONE —
        interactive persistence is transcript-derived, so text swallowed by a
        TUI dialog (the CLI's resume-from-summary picker) leaves no DB trace.
        Called from the three places the flush is abandoned: the
        confirm-and-retry watcher's give-up branch, the user-input cancel (there the text USUALLY
        sits safely in the composer — the breadcrumb may then be redundant,
        which is the acceptable side of the trade), and the close of a
        terminal whose watcher waited for its machine (``_close_held``). Length-gated so key
        residue never becomes a row; best-effort, off-loop. ``whole``: a
        person's held message the close found queued, short or long. Returns
        the write's task (the stop's give-back awaits it), None for no row."""
        if not self.chat_id:
            return None
        text = _breadcrumb_text(raw)
        if not text or (not whole and len(text) < _BREADCRUMB_MIN_CHARS):
            return None
        from core.session.transcript_tool_events import persist_event
        from storage import database as task_store
        block = {
            "type": wire.SYSTEM,
            "subtype": wire.SUBTYPE_UNDELIVERED_INPUT,
            "message": text,
        }
        async def _write() -> None:
            try:
                await asyncio.to_thread(
                    persist_event, task_store, self.chat_id, block,
                )
                logger.warning(
                    "interactive %s: %s — %d char(s) "
                    "persisted as undelivered-input breadcrumb",
                    self.session_id[:8], "held message not sent" if whole else "cold flush abandoned", len(text),
                )
            except Exception:
                logger.exception(
                    "interactive %s: undelivered-input breadcrumb persist "
                    "failed", self.session_id[:8],
                )
        return spawn(_write(), name="write", owner="interactive_session")

    def set_pending_seed(self, digest: str) -> None:
        """Stash a restored-history digest (DB-fallback) to prepend to the cold
        first prompt. Set by the spawn path right after the session is created and
        BEFORE the readiness flush, so :meth:`_emit_to_pty` pastes it ahead of the
        user's first prompt. No-op for an empty digest."""
        if digest:
            self._pending_seed_digest = digest

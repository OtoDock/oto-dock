"""What a pump writes on its chat's lane: the turn's text and previews folded into blocks, the
tools whose block is never saved, the blocks saved as rows (early for a steer or a
checkpoint), the chat row's updates, the cost baseline, the cost and usage job, and the
drain before ``all_done``. The turn's start and end jobs stay in ``stream_pump``."""

import asyncio
import functools
import logging
from typing import Any

import psycopg

from core.events import chat_writer, tool_roles, turn_checkpoint
from core.events.pump_event_handlers import _session_cumulative_cost
from core.events.pump_rows import _record_usage, _serialize_turn_rows, _stored_binding
from core.events.pump_viewers import PumpViewersMixin
from core.session.session_state import _chat_streaming_state
from storage import database as task_store
from storage.chat import open_turns
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock")


#: The platform's own delegate MCP tool: its call renders as the delegate
#: pill from the proxy's ``delegate_spawn`` frame, never as a tool block
#: (the dashboard's skip set carries the same name — ``lib/tools/roles.ts``).
DELEGATE_TOOL = "mcp__delegation-mcp__delegate"


# Chats whose in-flight turn will be RE-ADOPTED from the satellite after a
# proxy restart (Mode C). During graceful shutdown the pump must NOT persist
# the partial turn's blocks or cost — the recovery replay re-persists the
# full turn, so a shutdown flush would duplicate content + double-count cost.
_recovery_suppress_flush: set[str] = set()  # chat_id


def suppress_recovery_flush(chat_id: str) -> None:
    """Mark a chat's in-flight turn for satellite re-adopt: its pump skips the
    durable turn-block + cost persist so the post-restart replay doesn't
    duplicate them, and leaves the turn's open-turn record. The rows a steer
    or a checkpoint saved early stay: their ranges are in that record, and the
    replay writes only what they do not hold (``run_readopt._kept_rows``,
    ``ReplayOverlap``); a turn nothing replays keeps them, with the boot's
    closing row."""
    _recovery_suppress_flush.add(chat_id)


class PumpPersistMixin(PumpViewersMixin):
    """What a pump writes on its chat's lane: blocks, previews, checkpoints, the chat row, cost."""

    _last_save_at: float | None
    _search_owed: bool
    _db_msg_cutoff_id: int | None
    _cost_saved: bool

    # Tools that have dedicated events (task_spawn, plan_mode, the delegate
    # pill) — skip tool persistence: by ROLE, plus the platform's own
    # delegate MCP tool (the dashboard's skip set names the same constant).
    _SKIP_TOOL_PERSIST_ROLES = frozenset({tool_roles.SUBAGENT, tool_roles.PLAN_ENTER, tool_roles.PLAN_EXIT})

    @classmethod
    def _skips_tool_persist(cls, name: str) -> bool:
        return tool_roles.role_of(name) in cls._SKIP_TOOL_PERSIST_ROLES or name == DELEGATE_TOOL

    def _flush_pending_text(self):
        """Flush accumulated text to _turn_blocks as a text segment.

        Captures the current _meeting_agent so text blocks retain agent
        identity even when saved later (e.g. at PRODUCER_DONE when
        _meeting_agent has already been cleared by meeting_concluded).
        """
        text = "".join(self._pending_text)
        if text:
            block = self._stamp_speaker({"type": wire.TEXT, "content": text})
            if self._pending_note:
                block["note"] = True
            self._turn_blocks.append(block)
            live = _chat_streaming_state.get(self.chat_id)
            shown = live.get("live_blocks") if live else None
            if shown and shown[-1].get("type") == wire.LIVE_TEXT:
                self._live_twins[id(block)] = (block, shown[-1])
            self._pending_text.clear()

    def _stamp_speaker(self, block: dict) -> dict:
        """Stamp the current meeting speaker onto a block before it persists.

        Layer events spread the orchestrator's tag via ``**ed``
        (task_spawn/bg_command_spawn/delegate_spawn/system); this covers the
        PUMP-built blocks — text, thinking, tool, checklist, and the
        hook-queue artifact/question blocks — so their cards carry the
        speaker identity too. No-op outside meetings.
        """
        if self._meeting_agent:
            block["_meeting_agent"] = self._meeting_agent
        return block

    def _buffer_preview(self, evt: dict, identity: str, live: dict | None) -> None:
        """A deferred artifact (the document preview): replace the push of
        the same identity in place in the turn and live lists, else append;
        then hold the latest per identity for ``_flush_pending_previews``.
        A push a checkpoint already wrote, in the same turn of the same
        speaker, is replaced inside its own block, which its live block is
        while it shows, and its row is rewritten; any other save ends that
        (``_save_turn_blocks``: a steer's forwards the held previews first),
        so a push after it is a new row. The replaced push's snapshot is
        deleted after the rewrite: a page that loaded the chat since the
        checkpoint showed that version, and its card reads as no longer
        available until the flush."""
        key = evt[identity]
        old_snap = ""
        saved = self._preview_rows.get(key)
        if saved is not None:
            row, block = saved
            old_snap = block.get("snapshot_id") or ""
            block.clear()
            block.update(evt)
            self._rewrite_row(row, block)
            self._pending_previews[key] = block
        else:
            for i, block in enumerate(self._turn_blocks):
                if block.get("type") == evt["type"] and block.get(identity) == key:
                    old_snap = block.get("snapshot_id") or ""
                    self._turn_blocks[i] = evt
                    break
            else:
                self._turn_blocks.append(evt)
            self._pending_previews[key] = evt
            if live:
                for i, lb in enumerate(live["live_blocks"]):
                    if lb.get("type") == evt["type"] and lb.get(identity) == key:
                        live["live_blocks"][i] = evt
                        break
                else:
                    live["live_blocks"].append(evt)
        if old_snap and old_snap != evt.get("snapshot_id"):
            from services.media import preview_snapshots
            chat_writer.submit(
                self.chat_id,
                functools.partial(preview_snapshots.delete_snapshot, self.chat_id, old_snap),
                label="snapshot_delete",
            )

    async def _flush_pending_previews(self):
        """Forward buffered document previews to dashboard (called at turn end)."""
        if self._pending_previews:
            self._gc_snapshots_pending = True
        for evt in self._pending_previews.values():
            await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": evt})
        self._pending_previews.clear()
        self._preview_rows.clear()

    def _rewrite_row(self, ref: turn_checkpoint.RowRef, block: dict) -> None:
        """The row a checkpoint saved for ``block`` rewritten as it is now."""
        turn_checkpoint.rewrite_row(self.chat_id, ref, _serialize_turn_rows([block])[0][3])

    def _engine_turn_begins(self) -> None:
        """A new engine turn inside this pump's turn (its ranges start over,
        and so does the count of an app's notes it took)."""
        self._engine_done = False
        self.press_steers = 0
        turn_checkpoint.note_engine_turn(self.chat_id, self._turn_token, running=True)

    def _engine_turn_ended(self, *, noted: bool = False) -> None:
        """The engine's result arrived, after the DONE save: the rows are
        final. ``noted``: the save wrote the record's end with its rows. A
        turn kept for its replay writes nothing more."""
        self._engine_done = True
        if not noted and self.chat_id not in _recovery_suppress_flush:
            turn_checkpoint.note_engine_turn(self.chat_id, self._turn_token, running=False)

    def _save_turn_blocks(self, *, note_range: bool = False, early: bool = False,
                          upto: int | None = None,
                          engine_done: bool = False) -> asyncio.Future | None:
        """Persist the turn blocks accumulated so far, in order, off the loop.

        The rows are serialised HERE (the block dicts keep mutating on the
        loop afterwards — plan_review actions, live badges), the saved blocks
        leave the accumulator, and ONE writer job per call goes on the chat's
        lane: inserts → snapshot GC → the last message id. When the job lands
        the id-based cutoff advances and exactly the live blocks it persisted
        are trimmed from live_state (``turn_checkpoint.trim_list``, taken now)
        — never neither, never both for a viewer reconnecting. Returns the
        job's future, or None when nothing was queued. ``note_range``: the
        pump records the id range (a steer's save on a turn a restart may
        replay); ``early`` (a steer, a checkpoint): the open-turn record gets
        it inside the rows' transaction. ``upto`` makes it a checkpoint: the
        first ``upto`` blocks (``settled_prefix``), the row-less ones kept in
        front, the checklist segment going on, no search-row rebuild.
        ``engine_done``: the engine's result arrived, and the open-turn
        record's end of the engine turn lands in the rows' transaction.
        """
        if self.chat_id in _recovery_suppress_flush:
            # This turn will be re-adopted + re-persisted from the satellite
            # after the restart — a shutdown flush here would duplicate it.
            self._turn_blocks.clear()
            return None
        checkpoint = upto is not None
        todo = self._todo_block
        if not checkpoint:
            # The segment ends here, saved or already checkpointed: a
            # checklist after it is a new block, and so is a push of a held
            # preview a checkpoint wrote (a meeting speaker's turn end among
            # these saves).
            self._todo_block = self._todo_ref = None
            self._preview_rows.clear()
        prefix = self._turn_blocks[:upto]
        saved = [b for b in prefix if turn_checkpoint.rowed(b)] if checkpoint else prefix
        if not saved:
            if not checkpoint and self._search_owed:
                # Nothing left to write: the checkpoints' text still owes
                # the chat's search row.
                self._search_owed = False
                chat_writer.submit(self.chat_id, functools.partial(
                    task_store.rebuild_chat_search, self.chat_id), label="search_row")
            return None
        # A truncated replay writes only what the chat does not hold: the
        # rows and the checklist's reference read ``written``, everything
        # that follows the turn's blocks (the open tools' positions, the live
        # blocks' trim, the twins) reads ``saved``.
        written = saved
        if self.replay_overlap is not None:
            written, todo_row = self.replay_overlap.keep(
                saved, _serialize_turn_rows, todo_block=todo, early=early or checkpoint)
            if todo_row and todo is not None:
                # The checklist's row is the one saved before the cut.
                held = turn_checkpoint.RowRef(id=todo_row)
                if checkpoint:
                    self._todo_ref = held
                self._rewrite_row(held, todo)
        rows = _serialize_turn_rows(written)
        self._turn_blocks[:len(prefix)] = [b for b in prefix if not turn_checkpoint.rowed(b)] if checkpoint else []
        # The rows a later change rewrites, a checkpoint's alone (its segment
        # goes on): the checklist's and each held preview's (a later push of
        # its file in the same turn of the same speaker).
        previews = {id(b): key for key, b in self._pending_previews.items()} if checkpoint else {}
        refs = turn_checkpoint.row_refs(written, [b for b in written if id(b) in previews] + (
            [self._todo_block] if self._todo_block is not None else []))
        for _i, row, block in refs:
            if block is self._todo_block:
                self._todo_ref = row
            else:
                self._preview_rows[previews[id(block)]] = (row, block)
        # A tool still open is not in these rows: its live block stays, and
        # it lands at its start position in the blocks that follow.
        open_tools = list(self._active_tools.values())
        for b in open_tools:
            b["_insert_idx"] = b["_insert_idx"] - len(saved) if checkpoint else 0
        # A checkpoint runs no snapshot GC (it follows the turn's flush of
        # its previews) and leaves the search row to the next full save.
        gc_pending = search_owed = False
        if checkpoint:
            self._search_owed = True
        else:
            gc_pending, self._gc_snapshots_pending = self._gc_snapshots_pending, False
            search_owed, self._search_owed = self._search_owed, False
        chat_id = self.chat_id
        live = _chat_streaming_state.get(chat_id)
        live_list = live.get("live_blocks") if live else None
        trim = turn_checkpoint.trim_list(live_list or [], self._turn_blocks, open_tools,
                                         self._live_twins)
        trim_ids = {id(b) for b in trim}
        if checkpoint:
            self._checkpoint_trims |= trim_ids
            for b in saved:
                self._live_twins.pop(id(b), None)
        else:
            self._live_twins.clear()
        ranges = self._steer_saved_ranges if note_range else None
        token = self._turn_token if early or checkpoint or engine_done else ""
        self._last_save_at = asyncio.get_running_loop().time()

        def _job() -> int:
            before = task_store.get_last_chat_message_id(chat_id) if ranges is not None or token else 0
            ids: list[int] = []

            def _note(conn: psycopg.Connection, written: list[int]) -> None:
                if engine_done:
                    open_turns.note_engine_done_in(conn, chat_id, token, before or 0,
                                                   max(written, default=0))
                elif max(written, default=0):
                    open_turns.note_range_in(conn, chat_id, token, before or 0, max(written))

            # The row ids for a row rewritten later, the range note, the
            # search row left to the next full save: none on the plain save.
            extra: dict[str, Any] = {"ids": ids} if refs else {}
            if token:
                extra["in_txn"] = _note
            if checkpoint:
                extra["search"] = False
            # One transaction and ONE search-row rebuild for the turn's rows.
            task_store.add_chat_messages_batch(chat_id, [
                ("assistant", content, "", event_data) if role == "assistant"
                else ("event", "", event_type, event_data)
                for role, content, event_type, event_data in rows
            ], **extra)
            if engine_done and token and not rows:
                # A replay that already held every row: no transaction ran.
                open_turns.engine_turn_done(chat_id, token)
            for i, row, _block in refs:
                row.id = ids[i] if i < len(ids) else 0
            if search_owed and not any(role == "assistant" and content for role, content, _t, _d in rows):
                task_store.rebuild_chat_search(chat_id)
            if gc_pending:
                # The flushed preview rows are persisted now — prune this
                # chat's unreferenced version-pinned snapshots (dismissed
                # history etc.).
                try:
                    from services.media import preview_snapshots
                    preview_snapshots.gc_chat(chat_id)
                except (ImportError, OSError, psycopg.Error):
                    logger.debug("preview snapshot GC failed", exc_info=True)
            last = task_store.get_last_chat_message_id(chat_id)
            if ranges is not None:
                ranges.append((before or 0, last or 0))
            return last

        fut = chat_writer.submit(chat_id, _job, label="turn_blocks")

        def _landed(f: asyncio.Future) -> None:
            if checkpoint:
                self._checkpoint_trims -= trim_ids
            if f.cancelled() or f.exception() is not None:
                return
            # Advance the cutoff so the saved content (completed meeting
            # turns included) comes from chat_history on reconnect, not
            # truncated as in-flight.
            self._db_msg_cutoff_id = max(self._db_msg_cutoff_id or 0, f.result() or 0)
            # Trim exactly the blocks this job persisted; blocks appended
            # since (the next speaker) stay live. A superseding pump replaces
            # the live dict — then there is nothing of ours to trim.
            # ``trim`` keeps its dicts alive until here, so no block appended
            # since can have taken the address of one an eviction dropped.
            gone = {id(b) for b in trim}
            cur = _chat_streaming_state.get(chat_id)
            if (cur is not None and cur.get("live_blocks") is live_list
                    and live_list is not None):
                live_list[:] = [b for b in live_list if id(b) not in gone]

        fut.add_done_callback(_landed)
        return fut

    def _submit_chat_update(self, label: str, **fields) -> None:
        """A chat-row write that must land in order with this turn's rows but
        that nothing waits for (goal, compaction gauge, modes, thread id)."""
        chat_id = self.chat_id
        chat_writer.submit(
            chat_id, functools.partial(task_store.update_chat, chat_id, **fields),
            label=label,
        )

    def _seed_cost_baseline(self, row: dict) -> None:
        """The engine's saved running cost total for THIS session, off the
        chat row (`engine_cost_total` / `engine_cost_session_id`, written at
        every cumulative-cost turn): Claude Code ≥ 2.1.277 resumes a session
        from its saved total, and the in-memory baseline
        (`_session_cumulative_cost`) dies with the proxy process. Seeded only
        when the map still has no entry (a late callback on a stalled lane
        never overwrites what the METADATA branch already recorded) and only
        for the SAME session id (a fresh session on this chat — an engine
        switch, a rebuilt history — starts at 0, as ever)."""
        if self.session_id in _session_cumulative_cost:
            return
        if (row.get("engine_cost_session_id") or "") != self.session_id:
            return
        seeded = float(row.get("engine_cost_total") or 0.0)
        if seeded > 0:
            self._last_session_cost = seeded
            _session_cumulative_cost[self.session_id] = seeded

    def _submit_cost_job(self) -> asyncio.Future | None:
        """Persist cost + context + the usage rows, once per pump, as ONE lane
        job: the total_cost read-modify-write and the usage rows are atomic
        against any other writer of this chat. Fire on ANY token activity,
        not only cost>0, so $0 turns (local / unpriced providers) still
        persist token counts + message_count (analytics needs them). The
        subscription attribution is snapshotted on the loop now — an engine
        switch after the turn must not re-attribute it."""
        has_activity = (self._total_cost_delta > 0
                        or self._input_tokens or self._output_tokens)
        if self.chat_id in _recovery_suppress_flush:
            has_activity = False  # replay re-persists; don't double
        if not has_activity or self._cost_saved:
            return None
        self._cost_saved = True
        snap = self._usage_snapshot()
        chat_id = self.chat_id

        def _job() -> None:
            chat_row = task_store.get_chat(chat_id)
            if not chat_row:
                return
            self._stored_attribution(snap)
            old_cost = chat_row.get("total_cost") or 0
            updates = {"total_cost": old_cost + snap["total_cost_delta"]}
            if snap["context_used"] > 0:
                updates["context_used"] = snap["context_used"]
                updates["context_max"] = snap["context_max"]
            if snap["cache_write"] > 0:
                updates["cache_read"] = snap["cache_read"]
                updates["cache_write"] = snap["cache_write"]
                updates["output_tokens"] = snap["output_tokens"]
            task_store.update_chat(chat_id, **updates)
            _record_usage(chat_row, snap)

        return chat_writer.submit(chat_id, _job, label="turn_cost")

    def _usage_snapshot(self) -> dict:
        """Plain values for the cost job. The subscription that served this
        session is read NOW: the pool releases it on close/switch, which can
        happen before the job runs."""
        from services.engines import subscription_pool
        snap = {
            "session_id": self.session_id,
            "chat_id": self.chat_id,
            "scope": self.scope,
            "source_type": self.source_type,
            "total_cost_delta": self._total_cost_delta,
            "llm_cost_delta": self._llm_cost_delta,
            "input_tokens": self._input_tokens,
            "output_tokens": self._output_tokens,
            "cache_read": self._cache_read,
            "cache_write": self._cache_write,
            "context_used": self._context_used,
            "context_max": self._context_max,
            "mcp_cost_by_key": dict(self._mcp_cost_by_key),
            "meeting_cost_by_account": dict(self._meeting_cost_by_account),
            "sub_id": "default",
            "payer": None,
        }
        # Attribute the LLM turn to the subscription that served it, so the
        # pool can route new chats to the least-consumed account. The pool's
        # in-memory binding is read now; for a session it does not know
        # (outside the pool, or bound before a restart) the stored binding
        # the turn-start job read answers, or, when that job has not landed,
        # the cost job reads it (``_stored_attribution``).
        sub, payer = subscription_pool.bound_attribution(self.session_id)
        if self._binding_read:
            stored = self._stored_binding or {}
            if sub is None:
                sub = stored.get("subscription_id") or "default"
            if payer is None:
                payer = stored.get("user_sub") or ""
        snap["sub_id"] = sub or "default"
        snap["sub_unbound"] = sub is None
        if self.scope == "agent":
            snap["payer"] = payer
            snap["payer_unbound"] = payer is None
        return snap

    @staticmethod
    def _stored_attribution(snap: dict) -> None:
        """The cost job's half of the usage snapshot: the stored binding of a
        session the pool's memory did not know."""
        sub_unbound = snap.pop("sub_unbound", False)
        payer_unbound = snap.pop("payer_unbound", False)
        if not (sub_unbound or payer_unbound):
            return
        stored = _stored_binding(snap["session_id"]) or {}
        if sub_unbound:
            snap["sub_id"] = stored.get("subscription_id") or "default"
        if payer_unbound:
            snap["payer"] = stored.get("user_sub") or ""

    async def _cost_billed_for(self, session_id: str) -> bool:
        """``cost_billed`` for a metadata event: does this session's credential
        cost real money (API key / relay → shown) or is it a subscription /
        local-model activity estimate (→ hidden)? Resolved per event, on the
        DB executor (never the loop): one pump can span queued turns and a
        direct-llm provider switch re-binds the session between them, so a
        per-pump cache would stamp the previous kind. A failure answers True
        (show — today's behaviour)."""
        from services.engines import subscription_pool
        try:
            return await run_db(subscription_pool.session_cost_billed, session_id)
        except psycopg.Error:
            logger.debug("cost_billed lookup failed", exc_info=True)
            return True

    async def _drain_writes(self) -> None:
        """Await this chat's writer lane. Under a slow database the pump
        coroutine parks here while the loop keeps serving everyone else; a
        WARNING every 10 s names the wait (the loop watchdog cannot see a
        wait that leaves the loop free)."""
        waited = 0.0
        while not await chat_writer.drain(self.chat_id, timeout=10.0):
            if chat_writer.pending(self.chat_id) == 0:
                break  # the lane was cancelled — nothing more will land
            waited += 10.0
            logger.warning(
                "ChatStreamPump chat=%s: turn rows still landing "
                "after %.0fs — database slow?", self.chat_id, waited
            )

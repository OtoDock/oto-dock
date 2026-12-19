"""The prompts a turn holds on a person: permission, question and plan-review cards shown one
at a time (the rest buffered), their retire and resolve, the "needs your input" ping, and
the hook items of the permission queue (``_handle_perm_event``)."""

import functools
import json
import logging
import time
from typing import cast

import psycopg

from core import background, drain
from core.events import artifact_events, chat_writer, tool_roles
from core.events.artifact_events import artifact_event_from_perm_item
from core.events.pump_queue import PumpQueueMixin
from core.permission_modes import ASK_MODE
from core.session import session_kind
from core.session.session_state import (
    _chat_streaming_state,
    prompt_answered,
    prompt_waits,
)
from services.notifications import notification_manager
from storage import database as task_store
from storage.chat import open_turns
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock")


# A card retired because its hook caller went away is followed by the
# hook's retry of the same call (hooks/permission_gate.py: a stream that
# died silently is noticed at its 150 s read timeout, then retried with
# backoff): the retry's card shows without a second ping until this long
# after the retire; a later retry pings again.
_RETRY_QUIET_S = 180.0


# The drivers whose turns never ping for a held prompt: a task run reports
# by its notification mode, a meeting turn is not the person's own.
_NO_PING_DRIVERS = (session_kind.TASK.source_type, session_kind.MEETING.source_type)


# ---------------------------------------------------------------------------
# Module-level state for dashboard streaming
# ---------------------------------------------------------------------------

# Pending permission prompts per session (survives WebSocket reconnects)
_pending_permissions: dict[str, dict] = {}  # session_id -> perm event data


def _evict_latest(blocks: list[dict], kind: str) -> None:
    """Remove the LATEST block of ``kind`` (a placeholder the real artifact
    or its failure replaces) from a block list, in place."""
    for i in range(len(blocks) - 1, -1, -1):
        if blocks[i].get("type") == kind:
            blocks.pop(i)
            return


# The "needs your input" pings in flight (``ChatStreamPump._ping_needs_input``).
#: The owner of the held prompts' pings (``core.background``).
PING_OWNER = "prompt-pings"


def _call_key(perm_data: dict) -> str:
    """One tool call's identity across the hook's retries: its name and input."""
    return f"{perm_data.get('tool_name') or ''}\0" + json.dumps(
        perm_data.get("tool_input") or {}, sort_keys=True, default=str)


class PumpPromptsMixin(PumpQueueMixin):
    """The prompts a turn holds on a person, and the hook items of the permission queue."""

    async def resolve_active_permission(self):
        """Current permission resolved. Forward next from buffer if any."""
        if self._permission_active is not None:
            rid = self._permission_active.get("request_id") or ""
            self._pinged.pop(rid, None)
            if self._permission_active.get("event_type") == wire.ITEM_PLAN_REVIEW:
                self._reviews_answered[rid] = time.monotonic()
        self._permission_active = None
        live = _chat_streaming_state.get(self.chat_id)
        if live:
            live["pending_permission"] = None

        if self._permission_buffer:
            # Show next queued permission
            next_perm = self._permission_buffer.pop(0)
            await self._show_permission(next_perm)
        else:
            # No more pending — clear reconnect storage
            _pending_permissions.pop(self.session_id, None)
            self._note_card(None)

    def _note_card(self, perm_data: dict | None) -> None:
        """The card this turn waits on, on its open-turn record, so a turn
        the stop cuts while it waits is continued knowing it. Under the stop
        nothing clears it: a hook request the closing sockets cancelled
        retires its card here, and the person never answered."""
        if not self._turn_token or (perm_data is None and drain.stopping()):
            return
        card = "" if perm_data is None else json.dumps({
            "tool": perm_data.get("tool_name") or "",
            "request_id": perm_data.get("request_id") or "",
            "event_type": perm_data.get("event_type") or "",
        })
        chat_writer.submit(self.chat_id, functools.partial(
            open_turns.set_card, self.chat_id, self._turn_token, card), label="turn_card")

    async def _retire_prompt(self, request_id: str, *, caller_gone: bool) -> None:
        """A prompt's wait ended with no answer (``api/hooks/permission``
        ``_wait_on_person``): it leaves the buffer, the viewers drop its card,
        and when it holds the slot the next prompt shows. A plan review whose
        caller went away leaves the turn's blocks too, since the retried call
        raises its own; one that ran out or was released stays the
        transcript's record of the review."""
        if not request_id:
            return
        key = self._pinged.pop(request_id, None)
        if caller_gone and key is not None:
            self._retried[key] = time.monotonic()
        self._permission_buffer[:] = [
            p for p in self._permission_buffer if p.get("request_id") != request_id]
        if caller_gone:
            # Only the turn's unsaved blocks: a plan review is never a live
            # block (its card rides pending_permission).
            self._turn_blocks[:] = [
                b for b in self._turn_blocks
                if not (b.get("type") == wire.PLAN_REVIEW and b.get("request_id") == request_id)]
        await self._forward({"pump_type": wire.PUMP_WS_EVENT,
                             "event": {"type": wire.PROMPT_RETIRED, "request_id": request_id}})
        active = self._permission_active
        if active is not None and active.get("request_id") == request_id:
            await self.resolve_active_permission()

    def clear_permission_state(self):
        """Drop the active + buffered permission slots without advancing.

        Stop-and-send companion: the graceful interrupt's auto-deny releases
        the hook waiters (``resolve_session_permissions``) but nothing would
        clear the PUMP's slot — the drain turn's next permission would then
        buffer invisibly behind a dead card and hang the turn. (The Stop
        button never hits this: no drain follows it.) Buffered prompts are
        dropped, not shown — their waiters were just denied with the turn.
        """
        self._permission_active = None
        self._permission_buffer.clear()
        self._pinged.clear()
        _pending_permissions.pop(self.session_id, None)
        live = _chat_streaming_state.get(self.chat_id)
        if live:
            live["pending_permission"] = None

    async def _show_permission(self, perm_data: dict):
        """Set a permission as active and forward to WS."""
        self._permission_active = perm_data
        _pending_permissions[self.session_id] = perm_data
        live = _chat_streaming_state.get(self.chat_id)
        if live:
            live["pending_permission"] = perm_data
        self._note_card(perm_data)

        evt_type = perm_data.get("event_type", "")
        if evt_type == wire.ITEM_PLAN_REVIEW:
            filename = perm_data.get("filename", "")
            await self._forward(
                {"pump_type": wire.PUMP_PLAN_REVIEW, "perm_data": perm_data,
                 "filename": filename},
            )
            # The plan waits on the person like a permission does.
            self._ping_needs_input(perm_data, "Review the plan")
        elif evt_type == wire.ITEM_QUESTION_PROMPT:
            # Codex request_user_input: the daemon HOLDS the turn open on this
            # question, so the turn-end ping never fires for it. Do NOT touch
            # chat_status — the turn is still streaming (no "ready" flip
            # mid-held-turn).
            await self._forward(
                {"pump_type": wire.PUMP_QUESTION_PROMPT, "perm_data": perm_data},
            )
            qs = (perm_data.get("tool_input") or {}).get("questions") or []
            first_q = (qs[0].get("question") if qs and isinstance(qs[0], dict)
                       else "") or "Waiting for your answer"
            self._ping_needs_input(perm_data, first_q)
        else:
            forward_data = {"pump_type": wire.PUMP_PERMISSION_PROMPT, "perm_data": perm_data}
            # Include meeting agent identity so the frontend can show which agent is asking
            if perm_data.get("meeting_agent"):
                forward_data["meeting_agent"] = perm_data["meeting_agent"]
            await self._forward(forward_data)
            # The tool's input stays out of the body: it rides the push to
            # the phone, and a command or a URL can carry a secret.
            self._ping_needs_input(perm_data, f"Allow {perm_data.get('tool_name') or 'a tool'}?")

    def _ping_needs_input(self, perm_data: dict, body: str) -> None:
        """A held prompt just shown pings its person: the "needs your input"
        ephemeral (away and FCM aware), the only signal of a card that waits
        mid-turn (the turn-end ping waits for the turn). Never for a task or
        meeting turn, a meeting participant's card, a driver that sends its
        own parked notice, a card whose wait already ended (a dropped
        connection retires several at once, and retiring the active one shows
        the next for a moment), or the retry of a hook call whose first card
        pinged before its caller went away. Synchronous up to the spawn: the
        card is never held by the chat row read."""
        rid = str(perm_data.get("request_id") or "")
        if (not rid or (self.driver_tells_parked and not self.has_viewers)
                or perm_data.get("meeting_agent")
                or self.source_type in _NO_PING_DRIVERS or not prompt_waits(rid)):
            return
        key = _call_key(perm_data)
        now = time.monotonic()
        for k, at in list(self._retried.items()):
            if now - at > _RETRY_QUIET_S:
                del self._retried[k]
        self._pinged[rid] = key
        if self._retried.pop(key, None) is not None:
            return
        background.spawn(self._send_ping(rid, key, body), name=f"ping-{rid[:8]}", owner=PING_OWNER,
                         at_stop=background.FINISH)

    async def _send_ping(self, request_id: str, key: str, body: str) -> None:
        sent = False
        try:
            sent = await self._fire_ping(request_id, body)
        finally:
            if not sent:
                # Nothing reached the person, so the call's retry must not
                # stay quiet: before its retire the card is forgotten, after
                # it the retire's entry goes.
                if self._pinged.pop(request_id, None) is None:
                    self._retried.pop(key, None)

    async def _fire_ping(self, request_id: str, body: str) -> bool:
        chat_id = self.chat_id

        def _row_meeting_label() -> tuple[dict | None, bool, str]:
            row = task_store.get_chat(chat_id)
            if not row:
                return None, False, ""
            return (
                row,
                bool(task_store.get_active_meeting_for_chat(chat_id)),
                notification_manager.agent_label(row["agent"]) if row.get("agent") else "",
            )

        try:
            chat, in_meeting, label = await run_db(_row_meeting_label)
        except psycopg.Error:
            logger.debug("chat=%s: the needs-input ping's chat read failed", chat_id[:8],
                         exc_info=True)
            return False
        # Answered or released while the row was read: nothing waits.
        if not chat or in_meeting or not prompt_waits(request_id):
            return False
        # Answered or released while the person's place is read: nothing sent.
        return await notification_manager.fire_ephemeral(
            chat["user_sub"],
            title=f"{label or chat.get('agent') or ''} needs your input",
            body=body,
            chat_id=chat_id,
            mid_turn=True,
            # Answered, its waiter not gone yet: ``prompt_answered``'s tick.
            still_due=lambda: prompt_waits(request_id) and not prompt_answered(request_id),
        )

    async def _queue_or_show_permission(self, perm_data: dict):
        """Show permission if none active, otherwise buffer it."""
        if self._permission_active is None:
            await self._show_permission(perm_data)
        else:
            self._permission_buffer.append(perm_data)

    async def _handle_perm_event(self, perm_data: dict):
        """Handle a permission queue event — forward to WS or store for re-presentation."""
        evt_type = perm_data.get("event_type", "")
        live = _chat_streaming_state.get(self.chat_id)
        artifact = artifact_events.kind_of(evt_type)

        if artifact is not None:
            # One arm for the eleven artifact kinds; the table in
            # core/events/artifact_events.py says what each does. A block
            # kind (a gallery, a link, a file, a player, a ui page, a
            # preview, a placeholder) is stamped with the meeting speaker,
            # closes the pending text, evicts the latest placeholder of its
            # twin from the turn and live lists and is appended to both; a
            # removal kind (a failed generation or transcode) only evicts.
            # A deferred kind (the document preview) replaces the push of
            # the same file in place and waits for the turn's flush
            # (``_flush_pending_previews``) instead of being forwarded now.
            # Every artifact kind maps to a frame (artifact_events.KINDS).
            evt = cast("dict", artifact_event_from_perm_item(perm_data))
            if artifact.block:
                evt = self._stamp_speaker(evt)
                self._flush_pending_text()
            if artifact.evicts:
                _evict_latest(self._turn_blocks, artifact.evicts)
                if live:
                    _evict_latest(live["live_blocks"], artifact.evicts)
            if artifact.deferred:
                self._buffer_preview(evt, cast("str", artifact.identity), live)
                return
            if artifact.block:
                self._turn_blocks.append(evt)
            await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": evt})
            if live and artifact.block:
                live["live_blocks"].append(evt)
        elif evt_type == wire.ITEM_TOOL_RESULT:
            tool_name = perm_data["tool_name"]
            result_content = perm_data.get("result_content", "")
            tool_use_id = perm_data.get("tool_use_id", "") or ""
            await self._forward({"pump_type": wire.PUMP_WS_EVENT,
                "event": {"type": wire.TOOL_RESULT,
                           "tool_name": tool_name,
                           "tool_use_id": tool_use_id,
                           "summary": perm_data["summary"],
                           "result_content": result_content,
                           "is_error": bool(perm_data.get("is_error", False))}})
            # Attach result to its tool block. The hook's result and the CLI's
            # own tool_result frame reach the pump on two channels, so the
            # block may still be active or already closed into _turn_blocks
            # (the same dict the live list holds): with an id, the block is
            # found by that id alone, active first, then closed; a name match
            # would hand a closed call's output to a parallel call of the
            # same tool still running. The name is the key only for an older
            # CLI that sends no id.
            target = None
            if tool_use_id:
                target = self._active_tools.get(tool_use_id)
                if target is None:
                    target = next((b for b in reversed(self._turn_blocks)
                                   if b.get("type") == wire.PERSISTED_TOOL
                                   and b.get("tool_id") == tool_use_id), None)
            else:
                for t in self._active_tools.values():
                    if t["name"] == tool_name:
                        target = t
                        break
            if target is not None:
                target["tool_result"] = result_content
                target["result_summary"] = perm_data["summary"]
                target["is_error"] = bool(perm_data.get("is_error", False))
            elif tool_roles.role_of(tool_name) == tool_roles.SUBAGENT and tool_use_id:
                # A FOREGROUND subagent's final report (Agent tools are not
                # tracked in _active_tools — they have dedicated task_spawn
                # blocks). Attach it to the spawn block so the dashboard's
                # subagent pill can expand to the report; same dict ref is in
                # _turn_blocks (persists at DONE) and live_blocks (reconnect).
                # Background spawns are skipped — their PostToolUse result is
                # just the "launched" ack, and the real report arrives via
                # task_notification in a later turn.
                for blk in reversed(self._turn_blocks):
                    if (blk.get("type") == wire.TASK_SPAWN
                            and blk.get("tool_use_id") == tool_use_id):
                        if not blk.get("run_in_background"):
                            blk["tool_result"] = result_content
                        break
                if live:
                    for a in live.get("active_agents", []):
                        if (a.get("tool_use_id") == tool_use_id
                                and not a.get("background")):
                            a["tool_result"] = result_content
                            break
        elif evt_type == wire.ITEM_QUESTION:
            evt = self._stamp_speaker(
                {"type": wire.QUESTION, "tool_name": perm_data["tool_name"],
                 "tool_input": perm_data["tool_input"]})
            self._asked = True
            self._flush_pending_text()
            self._turn_blocks.append(evt)
            await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": evt})
            if live:
                live["live_blocks"].append(evt)
        elif evt_type == wire.ITEM_SETTINGS_CARD:
            # A setting's card (api/settings): a block of the turn like the
            # question card, no answer awaited, no value in it.
            evt = self._stamp_speaker(wire.settings_card_block(
                perm_data.get("setting", ""), perm_data.get("label", ""),
                int(perm_data.get("catalog_version") or 0)))
            self._flush_pending_text()
            self._turn_blocks.append(evt)
            await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": evt})
            if live:
                live["live_blocks"].append(evt)
        elif evt_type == wire.ITEM_ACTION_CARD:
            # An action card (api/cards): a block of the turn like the
            # settings card; the click goes to the act route, never here.
            evt = self._stamp_speaker(wire.action_card_block(
                str(perm_data.get("card_id") or ""), str(perm_data.get("title") or ""),
                str(perm_data.get("text") or ""), str(perm_data.get("note") or ""),
                list(perm_data.get("buttons") or []), list(perm_data.get("options") or [])))
            self._flush_pending_text()
            self._turn_blocks.append(evt)
            await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": evt})
            if live:
                live["live_blocks"].append(evt)
        elif evt_type == wire.ITEM_LIST_CARD:
            # A list card (api/cards): the kind and the filters alone; the
            # dashboard fetches the rows for the person when it renders.
            evt = self._stamp_speaker(wire.list_card_block(
                str(perm_data.get("kind") or ""), dict(perm_data.get("filters") or {}),
                str(perm_data.get("title") or ""), str(perm_data.get("person") or "")))
            self._flush_pending_text()
            self._turn_blocks.append(evt)
            await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": evt})
            if live:
                live["live_blocks"].append(evt)
        elif evt_type == wire.ITEM_PERMISSION_PROMPT:
            # Gate: only show one blocking prompt at a time
            await self._queue_or_show_permission(perm_data)
        elif evt_type == wire.ITEM_QUESTION_PROMPT:
            # Codex request_user_input — the daemon holds the turn open until
            # question_response resolves it, so this MUST reach the blocking-
            # prompt gate (card + reconnect replay); dropping it hangs the turn.
            await self._queue_or_show_permission(perm_data)
        elif evt_type == wire.ITEM_PLAN_REVIEW:
            plan_content = perm_data.get("plan", "")
            plan_tool_input = perm_data.get("tool_input", {})
            # Nothing waits on a Codex plan's card (its mark,
            # ``codex.plan_review.PLAN_BETWEEN_TURNS``): the turn ends with it.
            if plan_tool_input.get("between_turns"):
                self._plan_waits = True
            plan_filename = ""
            for key in ("planFilePath", "plan_file_path", "file_path"):
                val = plan_tool_input.get(key, "")
                if val:
                    plan_filename = val.rsplit("/", 1)[-1]
                    break
            if not plan_filename:
                # Reuse plan filename within the same chat to avoid duplicates
                # when the user edits the plan (same CLI plan file, new request_id)
                if self._plan_filename:
                    plan_filename = self._plan_filename
                else:
                    plan_filename = f"plan-{perm_data['request_id'][:8]}.md"
            self._plan_filename = plan_filename
            if self.chat_id and plan_content:
                chat_writer.submit(
                    self.chat_id,
                    functools.partial(task_store.add_chat_plan, self.chat_id,
                                      plan_filename, plan_content),
                    label="chat_plan",
                )
            enriched = {**perm_data, "filename": plan_filename}
            # Save plan_review event for DB history reconstruction
            self._flush_pending_text()
            self._turn_blocks.append({
                "type": wire.PLAN_REVIEW, "request_id": perm_data.get("request_id", ""),
                "plan": plan_content, "tool_input": plan_tool_input,
                "filename": plan_filename,
            })
            # Gate: only show one blocking prompt at a time
            await self._queue_or_show_permission(enriched)
        elif evt_type == wire.ITEM_PROMPT_RETIRED:
            await self._retire_prompt(perm_data.get("request_id", ""),
                                      caller_gone=bool(perm_data.get("caller_gone")))
        elif evt_type == wire.ITEM_MODE_RESTORED:
            mode = perm_data.get("mode") or ASK_MODE
            self._submit_chat_update("mode_restored", permission_mode=mode)
            await self._forward({"pump_type": wire.PUMP_MODE_RESTORED, "mode": mode})

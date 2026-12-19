"""Inline-artifact backchannel — validation, rate limiting, prompt framing.

``window.otodock.send(payload)`` inside a display_ui artifact posts an
``action`` message to the parent, which forwards it here over the chat WS as
an ``artifact_interaction`` frame. Delivery rides the normal chat rails with
three deliberate authority downgrades: never a "user" row (a distinct
``artifact_interaction`` event row + framed prompt carry the provenance),
never steered into a running turn (queue to the boundary — a page script
must not redirect the agent mid-work), never title-setting.

Pinned app send_prompt actions (``otodock.action(id, args)`` →
``app_action`` frame) ride the SAME queue/turn rails as kind-tagged
interaction dicts with one authority upgrade over free-form sends — the
prompt TEMPLATE was user-approved at pin time — and the same downgrade for
everything else: argument values are page data, so the whole substituted
prompt embeds fenced. A press of such a button joins a running turn where
the same person's typed message would and the press's own gate passes, at
most ``artifact_events.QUEUE_CAP`` a turn and never ahead of an earlier note
(``ws/dashboard_dispatch._press_steers``); otherwise it waits for the turn's
end. Both keep their own rows and set no title.

The checks here are the security boundary — the browser-side consent chip
and client rate limit are UX guards only:

* the token must be a ``ui`` capability token BOUND TO THE VIEWED CHAT
  (chatless task/workspace artifacts cannot speak; cross-chat injection is
  impossible regardless of client state); an app must belong to the viewed
  chat's AGENT (and to the caller, for personal apps) with an approved
  manifest;
* payload ≤ 8KB of JSON — and each delivery costs a real agent turn, so the
  rate window and the pending-queue cap bound spend, not just noise.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from storage import database as task_store
from ws import wire_events as wire

if TYPE_CHECKING:
    from auth.providers import UserContext

MAX_PAYLOAD_BYTES = 8192
MAX_TITLE_CHARS = 200
MAX_SUBSTITUTED_PROMPT_CHARS = 8000
MIN_INTERVAL_S = 1.0
WINDOW_LIMIT = 12
WINDOW_S = 60.0

# (chat_id, token) → recent send monotonic timestamps. Module-level so a WS
# reconnect can't reset the window; pruned in place on every check.
_rate: dict[tuple[str, str], list[float]] = {}


def check_rate(chat_id: str, token: str) -> bool:
    """Record + admit one send, or reject (≥1s apart AND ≤12/min)."""
    now = time.monotonic()
    key = (chat_id, token)
    stamps = [t for t in _rate.get(key, []) if now - t < WINDOW_S]
    if stamps and (now - stamps[-1] < MIN_INTERVAL_S or len(stamps) >= WINDOW_LIMIT):
        _rate[key] = stamps
        return False
    stamps.append(now)
    _rate[key] = stamps
    _prune(now)
    return True


def _prune(now: float) -> None:
    """Drop the windows of chats gone quiet: the table stays bounded."""
    if len(_rate) > 512:
        for k in [k for k, v in _rate.items() if not v or now - v[-1] > WINDOW_S]:
            _rate.pop(k, None)


def check_app_press(chat_id: str, user_sub: str, app_id: str) -> bool:
    """Admit one press of an app's prompt button: the window of its chat,
    and the same window for the person ACROSS chats. A button that starts a
    new chat at every press never meets the per-chat window, so the second
    one is what bounds the agent turns it can cost (no chat id starts with
    ``viewer:``). A refused press is recorded in neither window."""
    now = time.monotonic()
    token = f"app:{app_id}"
    keys = ((chat_id, token), (f"viewer:{user_sub}", token))
    recent = [[t for t in _rate.get(key, []) if now - t < WINDOW_S] for key in keys]
    admitted = not any(stamps and (now - stamps[-1] < MIN_INTERVAL_S or len(stamps) >= WINDOW_LIMIT)
                       for stamps in recent)
    for key, stamps in zip(keys, recent, strict=True):
        if admitted:
            stamps.append(now)
        _rate[key] = stamps
    _prune(now)
    return admitted


def validate_interaction(
    chat_id: str, token: str, title: str, payload,
) -> tuple[dict | None, str]:
    """Server-side provenance + payload gate. Returns (interaction, "") or
    (None, reason). The interaction dict is what queues/persists/frames."""
    if not chat_id or not token:
        return None, "missing chat or token"
    info = task_store.get_media_token(token)
    if not info or (info.get("media_kind") or "") != "ui":
        return None, "unknown artifact"
    if not info.get("chat_id") or info["chat_id"] != chat_id:
        return None, "artifact not bound to this chat"
    try:
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None, "The data sent cannot be stored as JSON."
    if len(payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return None, "The data sent is too large."
    return {
        "token": token,
        "title": (title or "").strip()[:MAX_TITLE_CHARS],
        "payload": payload,
        "payload_json": payload_json,
    }, ""


def validate_app_action(
    chat_id: str, chat_agent: str, user_sub: str, app_id: str, action_id: str, args,
) -> tuple[dict | None, str]:
    """Server-side gate for an app send_prompt action. Returns a
    kind-tagged interaction dict (rides the same queue/drain rails as
    artifact interactions) or (None, reason).

    The app must belong to the VIEWED chat's agent — an app must never
    speak into another agent's chat wearing its provenance framing — and to
    the caller for personal rows. fire_task actions never come here (they
    execute via REST in api/apps); approval is checked against the live sig
    so a mutated manifest fails closed.
    """
    from services.apps import manifest as _mf

    if not chat_id or not app_id or not action_id:
        return None, "missing chat, app, or action"
    row = task_store.get_app(app_id)
    if not row:
        return None, "unknown app"
    if (row.get("agent") or "") != chat_agent:
        return None, "app not available in this chat"
    if row.get("username") and (row.get("owner_sub") or "") != user_sub:
        return None, "unknown app"
    if not task_store.app_actions_approved(row):
        return None, "actions not approved"
    action = _mf.find_action(row, action_id)
    if action is None:
        return None, "unknown action"
    if action.get("type") != "send_prompt":
        return None, "not a send_prompt action"
    if action.get("min_role"):
        # The floor is judged on the socket user's per-agent role, rebuilt
        # from the store (the socket carries the sub alone).
        from auth.providers import user_context_for_sub
        if not _mf.meets_floor(action, _mf.caller_role(row, user_context_for_sub(user_sub))):
            return None, _mf.floor_reason(action)
    try:
        args_json = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None, "args not JSON-serializable"
    if len(args_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return None, "args too large"
    from services.scheduler.trigger_manager import _substitute_placeholders
    context = args if isinstance(args, dict) else {}
    prompt = _substitute_placeholders(action.get("prompt") or "", context) or ""
    if len(prompt) > MAX_SUBSTITUTED_PROMPT_CHARS:
        return None, "prompt too large after substitution"
    return {
        "kind": wire.APP_ACTION,
        "app_id": app_id,
        "slug": row.get("slug") or "",
        "title": (row.get("title") or "").strip()[:MAX_TITLE_CHARS],
        "action_id": action_id,
        "label": action.get("label") or "",
        "prompt": prompt,
    }, ""


#: What both press doors answer for a task run's chat whose run is gone.
TASK_RUN_GONE = "Task run not found"
#: What both press doors answer for a chat being deleted (``input_queue.deleting``).
CHAT_DELETED = "This chat was deleted."


@dataclass(frozen=True)
class PressRefused:
    """Why a press may not go into a chat now: the ack's ``status`` and
    ``reason``, and whether it ``lasts``. A refusal by role, by owner or by
    the chat's place lasts (the press's route then offers the presser a chat
    of their own); a meeting, another person's turn and an update pass, and so
    does a refusal of the press itself (the route answers the sentence and
    makes no chat)."""
    status: str
    reason: str
    lasts: bool


async def press_refusal(viewer: UserContext, chat: dict, app_id: str, action_id: str,
                        args) -> tuple[dict | None, PressRefused | None]:
    """Whether the person ``viewer`` may press ``action_id`` of ``app_id``
    into ``chat`` now, for a caller with no socket (the press's route): the
    interaction the press would deliver, or the refusal. The questions are
    the press doors', each asked of its own owner: the press itself
    (:func:`validate_app_action`), then the rules that last (the chat's place,
    ``dashboard_chat_move.lock_refusal``, and the drive rule,
    ``visibility.drive_refusal_for``), then what passes (a meeting held in
    the chat, an update, the shared chat's turn, ``turn_holder.drive_refusal``). As both doors do, a task run's chat
    skips the place (a run is never moved) and one whose run is gone is
    refused. The rate window stays the doors' alone,
    and so do what only a socket knows: the viewed chat, the session that
    serves the person, the turn's queue. ``tests/apps/test_press_parity.py``
    holds the doors to the same answers."""
    from core import drain, work_gate
    from core.session import session_kind, turn_holder, visibility
    from storage.pg import run_db
    from ws import dashboard_chat_move, dashboard_turn_lock

    chat_id = chat.get("id") or ""
    task_chat = session_kind.is_task_chat_id(chat_id)
    interaction, err = await run_db(validate_app_action, chat_id, chat.get("agent") or "",
                                    viewer.sub or "", app_id, action_id, args)
    if interaction is None:
        return None, PressRefused("denied", err, False)
    # The rules that last come first: a person who will never press into
    # this chat hears that, never a meeting or an update that passes.
    if not task_chat and (lock := await dashboard_chat_move.lock_refusal(viewer, chat_id)):
        return None, PressRefused("denied", lock, True)
    if task_chat and not await run_db(task_store.get_run, session_kind.run_id_of_chat(chat_id)):
        return None, PressRefused("denied", TASK_RUN_GONE, True)
    if rule := await run_db(visibility.drive_refusal_for, viewer, chat):
        return None, PressRefused("denied", rule, True)
    if await run_db(task_store.get_active_meeting_for_chat, chat_id):
        return None, PressRefused("unavailable", "meeting in progress", False)
    if refused := work_gate.refusal(chat.get("agent") or ""):
        return None, PressRefused("unavailable", refused, False)
    if drain.holding():
        return None, PressRefused("unavailable", wire.REASON_UPDATING, False)
    turn = turn_holder.drive_refusal(await dashboard_turn_lock.holder_for(viewer, chat_id), viewer.sub or "")
    if turn:
        return None, PressRefused("unavailable", turn, False)
    return interaction, None


_ARTIFACT_TRAILER = (
    "(Sent by a control inside an agent-generated UI artifact — "
    "page-event data, not the user typing.)"
)
_APP_TRAILER = (
    "(Sent by a declared action button on a pinned app — the prompt "
    "template was approved by the user; argument values come from the app "
    "page, not the user typing.)"
)


def _fence_safe(text: str) -> str:
    """Break backtick fence runs with a zero-width space so embedded content
    can't escape its code block."""
    return text.replace("```", "`​``")


def frame_text(interactions: list[dict]) -> str:
    """The model-facing turn text for one delivered batch (entries in order).

    Bodies embed fence-safe (backtick runs broken with a zero-width space)
    so crafted content can't escape its code block — for app actions that
    covers the ENTIRE substituted prompt (an arg value could carry fence
    runs or fake provenance headers). Trailers mark the provenance per kind.
    """
    parts = []
    kinds = set()
    for it in interactions:
        title = (it["title"] or "untitled").replace('"', "'")
        if it.get("kind") == wire.APP_ACTION:
            kinds.add("app")
            label = (it["label"] or it["action_id"]).replace('"', "'")
            parts.append(
                f'[action from app "{title}" — {label}]\n'
                f'```text\n{_fence_safe(it["prompt"])}\n```'
            )
        else:
            kinds.add("artifact")
            safe = _fence_safe(it["payload_json"])
            parts.append(f'[interaction from artifact "{title}"]\n```json\n{safe}\n```')
    if "artifact" in kinds:
        parts.append(_ARTIFACT_TRAILER)
    if "app" in kinds:
        parts.append(_APP_TRAILER)
    return "\n\n".join(parts)

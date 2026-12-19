"""An item's chat: the chat a session linked to one item of an app, which a
prompt button naming ``chat_of`` sends a note to.

The session links its own chat: the platform takes the chat from the
session, never from what the agent writes, and only a session that is one
chat's (no meeting, no call, no app press, no outside session) links. A
task run's session links its run's chat. The newest link of an item wins.
This module is the one reader and writer of ``app_item_chats``
(``storage/apps/db_app_items.py``). Synchronous: call it off the loop.
"""

from __future__ import annotations

import re

from storage.apps import db_app_items

#: An item's key, as an app names it: an id of its own.
ITEM_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")

ITEM_REFUSED = "The item's key is 1 to 128 letters, digits, dots, colons, dashes or underscores."
NO_CHAT = "This session has no chat of its own to link."
SEVERAL_CHATS = "This session names more than one chat, so it links none."
MEETING = "A meeting's session links no chat."
CALL = "A call's chat links no item."
PRESS = "An app's button links no chat."
OUTSIDE = "An outside session links no chat."
SHARED_ROLE = "Linking an item of a shared app takes the editor role or above."


def chat_of_session(ctx, session_id: str, *, meeting: bool) -> tuple[str, str]:
    """The one chat ``session_id`` may link, and "" ; or "" and why not.
    ``meeting`` is the hook route's own word for a meeting's session."""
    from core.session.visibility import is_phone_chat_owner
    from services.phone import call_chats
    from storage import database as task_store
    if getattr(ctx, "app_press", False):
        return "", PRESS
    if getattr(ctx, "is_external", False):
        return "", OUTSIDE
    if meeting:
        return "", MEETING
    ids = [c["id"] for c in task_store.chats_of_session(session_id)]
    if not ids:
        return "", NO_CHAT
    if len(ids) > 1:
        return "", SEVERAL_CHATS
    chat = task_store.get_chat(ids[0]) or {}
    if is_phone_chat_owner(chat.get("user_sub") or "") or call_chats.holds(ids[0]):
        return "", CALL
    return ids[0], ""


def link(row: dict, item: str, chat_id: str) -> None:
    """Link ``item`` of ``row`` to ``chat_id``. ``ValueError`` with its
    sentence for a key an app may not use."""
    if not isinstance(item, str) or ITEM_RE.fullmatch(item) is None:
        raise ValueError(ITEM_REFUSED)
    db_app_items.link(row["id"], item, chat_id)


def chat_of(row: dict, item: str) -> str | None:
    """The chat linked to ``item`` of ``row``, None with none or a bad key."""
    if not isinstance(item, str) or ITEM_RE.fullmatch(item) is None:
        return None
    return db_app_items.chat_of(row["id"], item)


def may_press_into(viewer, chat: dict) -> bool:
    """Whether a press of the person ``viewer`` may go into an item's
    ``chat``, before the press doors' own rule (``press_refusal``): they may
    open it; a chat of one person is theirs (an admin's right to open every
    chat is no part of a press); and it holds no live terminal (a press is
    never typed into another chat's terminal, which no server check sees).
    Synchronous."""
    from core.session import interactive_registry, visibility
    if not visibility.can_access_chat(viewer, chat):
        return False
    owner = chat.get("user_sub") or ""
    if owner and not visibility.is_synthetic_owner(owner) and owner != viewer.sub:
        return False
    return interactive_registry.find_live_for_chat(chat.get("id") or "") is None

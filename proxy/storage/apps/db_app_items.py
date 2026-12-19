"""An item's chat (``app_item_chats``): which chat a session linked to one
item of an app. ``services/apps/item_chats.py`` is the one reader and
writer; the routes call it, never this module.

Synchronous psycopg calls, run through ``run_db`` / ``asyncio.to_thread``
like the other app stores.
"""

from __future__ import annotations

from datetime import datetime, timezone

from storage.pg import get_conn

#: The links one app keeps; the oldest goes past it.
LINKS_MAX = 10_000


def link(app_id: str, item: str, chat_id: str) -> None:
    """``chat_id`` is the chat of ``item`` from now on, whatever chat was."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_item_chats (app_id, item, chat_id, linked_at) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (app_id, item) DO UPDATE SET chat_id = EXCLUDED.chat_id, linked_at = EXCLUDED.linked_at",
            (app_id, item, chat_id, now),
        )
        conn.execute(
            "DELETE FROM app_item_chats WHERE app_id = %s AND item NOT IN ("
            "SELECT item FROM app_item_chats WHERE app_id = %s ORDER BY linked_at DESC, item LIMIT %s)",
            (app_id, app_id, LINKS_MAX),
        )
        conn.commit()


def chat_of(app_id: str, item: str) -> str | None:
    """The chat linked to ``item``, None with no link."""
    with get_conn() as conn:
        row = conn.execute("SELECT chat_id FROM app_item_chats WHERE app_id = %s AND item = %s",
                           (app_id, item)).fetchone()
    return row["chat_id"] if row else None

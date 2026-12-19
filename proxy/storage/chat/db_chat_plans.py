"""A chat's plans (``chat_plans``): stored, their status, listed, and whether another
chat holds one.

Part of the ``storage.database`` facade through ``storage.chat.db_chats``; import names from
``storage.database`` rather than this module directly. All functions are synchronous.
"""

from datetime import datetime, timezone

from storage.pg import get_conn

# --- Chat plans ---

def add_chat_plan(chat_id: str, filename: str, content: str,
                  status: str = "pending") -> int:
    """Insert or update a plan. If a plan with the same filename exists for this
    chat, update its content and status instead of creating a duplicate."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM chat_plans WHERE chat_id=%s AND filename=%s",
            (chat_id, filename),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE chat_plans SET content=%s, status=%s, created_at=%s WHERE id=%s",
                (content, status, now, existing["id"]),
            )
            conn.commit()
            return existing["id"]
        cur = conn.execute(
            """INSERT INTO chat_plans (chat_id, filename, content, status, created_at)
               VALUES (%s,%s,%s,%s,%s) RETURNING id""",
            (chat_id, filename, content, status, now),
        )
        row_id = cur.fetchone()["id"]
        conn.commit()
        return row_id


def update_chat_plan_status(chat_id: str, filename: str, status: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE chat_plans SET status=%s WHERE chat_id=%s AND filename=%s",
            (status, chat_id, filename),
        )
        conn.commit()
        return cur.rowcount > 0


def get_chat_plans(chat_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_plans WHERE chat_id=%s ORDER BY id ASC",
            (chat_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def chat_plan_held_elsewhere(filename: str, chat_id: str) -> bool:
    """Whether a chat other than ``chat_id`` holds a saved plan row named
    ``filename`` (any chat's row when ``chat_id`` is empty)."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM chat_plans WHERE filename=%s AND chat_id<>%s LIMIT 1",
            (filename, chat_id or ""),
        ).fetchone() is not None

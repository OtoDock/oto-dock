"""The messages queued behind a chat's running turn (``chat_input_queue``):
enqueued, listed, deleted, and the chats holding some.

Part of the ``storage.database`` facade through ``storage.chat.db_chats``; import names from
``storage.database`` rather than this module directly. All functions are synchronous.
"""

from datetime import datetime, timezone

from storage.pg import get_conn


def list_chats_with_waiting_input(execution_target: str,
                                  session_ids: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Chats holding messages in ``chat_input_queue`` that run on one machine:
    pinned to it by ``execution_target``, or running one of ``session_ids``
    (the sessions the platform holds there; a chat with an empty target).
    A candidate set for the reconnect pass, not a claim."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT c.id FROM chat_input_queue q JOIN chats c ON c.id = q.chat_id "
            "WHERE c.execution_target = %s OR c.session_id = ANY(%s)",
            (execution_target, list(session_ids)),
        ).fetchall()
        return sorted(r["id"] for r in rows)


def enqueue_chat_input(chat_id: str, queue_id: str, author_sub: str, *, text: str,
                       cli_text: str, event_data: str, images: str,
                       origin_conn: str) -> dict | None:
    """Insert one waiting message (``chat_input_queue``), or None when the
    chat already holds that ``queue_id`` (a re-send after a reconnect)."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        row = conn.execute(
            """INSERT INTO chat_input_queue
                   (chat_id, queue_id, author_sub, text, cli_text, event_data, images,
                    origin_conn, created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (chat_id, queue_id) DO NOTHING
               RETURNING *""",
            (chat_id, queue_id, author_sub, text, cli_text, event_data, images,
             origin_conn, now),
        ).fetchone()
        conn.commit()
    return dict(row) if row else None


def chats_with_queued_input() -> list[str]:
    """Every chat holding messages in ``chat_input_queue`` (the boot arms
    each one's delivery)."""
    with get_conn() as conn:
        rows = conn.execute("SELECT DISTINCT chat_id FROM chat_input_queue").fetchall()
    return sorted(r["chat_id"] for r in rows)


def queued_chats_of(author_sub: str) -> list[dict]:
    """The chats holding messages ``author_sub`` queued: ``id``, ``agent``,
    ``user_sub`` (the owner)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT c.id, c.agent, c.user_sub FROM chat_input_queue q "
            "JOIN chats c ON c.id = q.chat_id WHERE q.author_sub = %s",
            (author_sub,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_chat_input_queue(chat_id: str) -> list[dict]:
    """The chat's waiting messages in queue order."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_input_queue WHERE chat_id=%s ORDER BY id",
            (chat_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_chat_input(chat_id: str, queue_id: str) -> dict | None:
    """Remove one waiting message; the row it was, or None when none."""
    with get_conn() as conn:
        row = conn.execute(
            "DELETE FROM chat_input_queue WHERE chat_id=%s AND queue_id=%s RETURNING *",
            (chat_id, queue_id),
        ).fetchone()
        conn.commit()
    return dict(row) if row else None


def take_chat_inputs_on(conn, chat_id: str) -> list[dict]:
    """Remove every waiting message of the chat on ``conn``, inside the
    caller's transaction: the rows that went, in queue order."""
    rows = conn.execute(
        "DELETE FROM chat_input_queue WHERE chat_id=%s RETURNING *", (chat_id,),
    ).fetchall()
    return sorted((dict(r) for r in rows), key=lambda r: r["id"])


def delete_chat_inputs_where(*, chat_id: str = "", author_sub: str = "",
                             origin_conn: str = "") -> list[dict]:
    """Remove the waiting messages a connection queued (``origin_conn``) or a
    person queued (``author_sub``), in one chat when ``chat_id`` is given:
    the rows that went, for the chats' frames. Nothing without a person or
    a connection to match."""
    if not (author_sub or origin_conn):
        return []
    where, args = [], []
    for col, val in (("chat_id", chat_id), ("author_sub", author_sub),
                     ("origin_conn", origin_conn)):
        if val:
            where.append(f"{col}=%s")
            args.append(val)
    with get_conn() as conn:
        rows = conn.execute(
            f"DELETE FROM chat_input_queue WHERE {' AND '.join(where)} "
            "RETURNING chat_id, queue_id",
            tuple(args),
        ).fetchall()
        conn.commit()
    return [dict(r) for r in rows]

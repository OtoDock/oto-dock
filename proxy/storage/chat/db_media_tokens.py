"""Media tokens (``media_tokens``): the capability URLs of a chat's audio and video,
minted, re-pointed, read and swept when they expire.

Part of the ``storage.database`` facade through ``storage.chat.db_chats``; import names from
``storage.database`` rather than this module directly. All functions are synchronous.
"""

from datetime import datetime, timezone

from storage.pg import get_conn

# --- Media tokens (audio/video capability URLs; see schema.media_tokens) ---

def create_media_token(
    token: str,
    abs_path: str,
    *,
    mime: str = "",
    media_kind: str = "",
    chat_id: str | None = None,
    session_id: str = "",
    machine_id: str | None = None,
    cache_owned: bool = False,
    expires_at: str = "",
    origin_path: str = "",
    owner_sub: str = "",
    agent: str = "",
) -> None:
    """Persist a media capability token. `expires_at` empty = no expiry (the
    row lives until its chat is deleted via CASCADE); set it for workspace
    (chat_id=None) tokens so the TTL sweep can reap them. `origin_path` is the
    satellite-host abs path (Desktop/Downloads) so `serve_media` can re-pull it
    from the laptop on replay instead of retaining a copy. `owner_sub`/`agent`
    are the serve-time access stamps (see `api.media.access`)."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO media_tokens
               (token, abs_path, mime, media_kind, chat_id, session_id,
                machine_id, cache_owned, created_at, expires_at, origin_path,
                owner_sub, agent)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (token, abs_path, mime, media_kind, chat_id, session_id,
             machine_id, 1 if cache_owned else 0, now, expires_at, origin_path,
             owner_sub, agent),
        )
        conn.commit()


def update_media_token_path(token: str, abs_path: str, *, mime: str | None = None) -> None:
    """Repoint a token at a freshly re-pulled / transcoded file (satellite-host
    replay). Updates abs_path, and mime when given."""
    with get_conn() as conn:
        if mime is not None:
            conn.execute(
                "UPDATE media_tokens SET abs_path=%s, mime=%s WHERE token=%s",
                (abs_path, mime, token),
            )
        else:
            conn.execute(
                "UPDATE media_tokens SET abs_path=%s WHERE token=%s",
                (abs_path, token),
            )
        conn.commit()


def get_media_token(token: str) -> dict | None:
    """Return the token row, or None if missing/expired. Purges on expiry."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM media_tokens WHERE token=%s", (token,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        exp = d.get("expires_at") or ""
        if exp:
            try:
                if datetime.now(timezone.utc) > datetime.fromisoformat(exp):
                    conn.execute("DELETE FROM media_tokens WHERE token=%s", (token,))
                    conn.commit()
                    return None
            except ValueError:
                pass  # malformed expiry → treat as non-expiring
        return d


def get_cache_owned_media_for_chat(chat_id: str) -> list[dict]:
    """A chat's cache-owned (proxy-side copy) media rows: what places each
    copy (``abs_path``, ``session_id``, ``agent``, ``cache_owned``), safe to
    remove when the chat is deleted. Agent-tree files are not cache_owned."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT abs_path, session_id, agent, cache_owned FROM media_tokens "
            "WHERE chat_id=%s AND cache_owned=1",
            (chat_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def sweep_expired_media_tokens() -> list[dict]:
    """Delete expired media_tokens and return the rows deleted (what places
    each file: ``abs_path``, ``session_id``, ``agent``, ``cache_owned``), so
    the caller removes the cache-owned copies
    (``media_pipeline.remove_cache_copies``; storage opens no file).
    Best-effort; safe to call periodically."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            "DELETE FROM media_tokens WHERE expires_at <> '' AND expires_at < %s "
            "RETURNING abs_path, session_id, agent, cache_owned",
            (now_iso,),
        ).fetchall()
        conn.commit()
        return [dict(r) for r in rows]

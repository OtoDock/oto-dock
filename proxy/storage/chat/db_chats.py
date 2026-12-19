"""Chat and message queries. The chat lists, wakes, inputs, retention, media
tokens and plans have modules of their own (``db_chat_lists``,
``db_chat_wakes``, ``db_chat_inputs``, ``db_chat_retention``,
``db_media_tokens``, ``db_chat_plans``), re-exported here.

Part of the ``storage.database`` facade; import names from
``storage.database`` rather than this module directly. All functions are
synchronous (called via ``asyncio.to_thread`` from async code).
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import psycopg

from core.permission_modes import ASK_MODE
from core.session import session_kind
from storage.chat.db_chat_inputs import (
    chats_with_queued_input as chats_with_queued_input,
    delete_chat_input as delete_chat_input,
    delete_chat_inputs_where as delete_chat_inputs_where,
    enqueue_chat_input as enqueue_chat_input,
    list_chat_input_queue as list_chat_input_queue,
    list_chats_with_waiting_input as list_chats_with_waiting_input,
    queued_chats_of as queued_chats_of,
)
from storage.chat.db_chat_lists import (
    SEARCH_QUERY_MAX as SEARCH_QUERY_MAX,
    list_chats as list_chats,
    list_task_chats as list_task_chats,
    list_unread_finished_chats as list_unread_finished_chats,
    search_chats as search_chats,
    search_task_chats as search_task_chats,
)
from storage.chat.db_chat_plans import (
    add_chat_plan as add_chat_plan,
    chat_plan_held_elsewhere as chat_plan_held_elsewhere,
    get_chat_plans as get_chat_plans,
    update_chat_plan_status as update_chat_plan_status,
)
from storage.chat.db_chat_retention import (
    flag_chats_for_retention as flag_chats_for_retention,
    get_all_session_refs as get_all_session_refs,
    get_phone_chats as get_phone_chats,
    get_protected_session_refs as get_protected_session_refs,
    get_remote_retention_candidate_chats as get_remote_retention_candidate_chats,
    get_retention_candidate_chats as get_retention_candidate_chats,
    get_session_refs_by_target as get_session_refs_by_target,
)
from storage.chat.db_chat_wakes import (
    PAST_DAY as PAST_DAY,
    WAKE_NOTE as WAKE_NOTE,
    append_pending_delegate_wake as append_pending_delegate_wake,
    claim_pending_delegate_wake as claim_pending_delegate_wake,
    claim_pending_notes as claim_pending_notes,
    claim_pending_wake_records as claim_pending_wake_records,
    drop_pending_wakes_of as drop_pending_wakes_of,
    keep_past_day as keep_past_day,
    list_chats_with_due_wakes as list_chats_with_due_wakes,
    list_chats_with_pending_wakes as list_chats_with_pending_wakes,
    past_its_day as past_its_day,
    pending_wake_agents_of as pending_wake_agents_of,
    put_back as put_back,
    wake_records as wake_records,
)
from storage.chat.db_media_tokens import (
    create_media_token as create_media_token,
    get_cache_owned_media_for_chat as get_cache_owned_media_for_chat,
    get_media_token as get_media_token,
    sweep_expired_media_tokens as sweep_expired_media_tokens,
    update_media_token_path as update_media_token_path,
)
from storage.pg import get_conn

logger = logging.getLogger("db_chats")

# The persisted role words the store reads back: a person's turn, and the
# two roles whose text the search row indexes.
_ROLE_USER = "user"
_SEARCHED_ROLES = ("user", "assistant")


# --- Chat Search (tsvector) ---


# The most text one chat's search row indexes, its newest. Postgres refuses
# a tsvector past 1 MB (counted in unique lexemes, not characters), and a
# refused rebuild would leave the row stale for good, its new words never
# found: two million characters of prose stay far below it (a chat of 1.2 M
# characters makes a 140 kB vector), and text dense in unique tokens (pasted
# paths, hashes) that still passes it is indexed again on a halved window,
# down to the floor.
_SEARCH_CONTENT_MAX = 2_000_000
_SEARCH_CONTENT_FLOOR = 20_000


def _newest_text(contents: list[str], window: int) -> str:
    """The newest ``window`` characters of a chat's texts (``contents``
    newest first), in reading order; a text bigger than the window keeps
    its tail."""
    newest: list[str] = []
    size = 0
    for text in contents:
        size += len(text) + 1
        if size > window:
            if not newest:
                newest.append(text[-window:])
            break
        newest.append(text)
    return "\n".join(reversed(newest))


def _rebuild_chat_search_row(conn, chat_id: str) -> None:
    """Rebuild the search row for a single chat from its messages + title:
    the newest ``_SEARCH_CONTENT_MAX`` characters of its text, in order (a
    vector Postgres refuses is built again from half the window).

    Must be called with an open connection (caller manages commit).
    """
    chat = conn.execute(
        "SELECT user_sub, agent, title FROM chats WHERE id=%s", (chat_id,)
    ).fetchone()
    if not chat:
        return
    contents = [m["content"] for m in conn.execute(
        "SELECT content FROM chat_messages WHERE chat_id=%s AND role IN ('user','assistant') "
        "AND content != '' ORDER BY id DESC",
        (chat_id,),
    ).fetchall()]
    window = _SEARCH_CONTENT_MAX
    while True:
        try:
            # A savepoint: a refused vector costs only this try.
            with conn.transaction():
                conn.execute(
                    """INSERT INTO chat_search (chat_id, user_sub, agent, title, content)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (chat_id) DO UPDATE SET
                           title = EXCLUDED.title, content = EXCLUDED.content""",
                    (chat_id, chat["user_sub"], chat["agent"], chat["title"] or "",
                     _newest_text(contents, window)),
                )
            return
        except psycopg.errors.ProgramLimitExceeded:
            if window <= _SEARCH_CONTENT_FLOOR:
                raise
            window //= 2


# Latest-run join for task-run chats: multi-round continues share one chat, so
# the sidebar row reflects the newest run's status/task. LEFT JOIN dynamic_tasks
# for the human task name — NULL when the task row is gone (one-time tasks
# hard-delete after firing), so the client can fall back to the chat title
# instead of labeling rows with a raw task_id.
# A failed search-row rebuild (the 1 MB tsvector cap, a lock timeout) leaves
# the chat's search row stale; the WARNING is rate-limited, with a count.
_REBUILD_WARN_EVERY_S = 60.0
_rebuild_warned_at = 0.0
_rebuild_warn_suppressed = 0
_rebuild_warn_lock = threading.Lock()


def _warn_rebuild_failed(chat_id: str, exc: BaseException) -> None:
    global _rebuild_warned_at, _rebuild_warn_suppressed
    with _rebuild_warn_lock:
        now = time.monotonic()
        if now - _rebuild_warned_at < _REBUILD_WARN_EVERY_S:
            _rebuild_warn_suppressed += 1
            return
        more, _rebuild_warn_suppressed = _rebuild_warn_suppressed, 0
        _rebuild_warned_at = now
    logger.warning(
        "chat_search rebuild failed for %s: %s%s", chat_id, exc,
        f" ({more} more since the last warning)" if more else "",
    )


def rebuild_chat_search(chat_id: str) -> None:
    """Rebuild one chat's search row in its own transaction (a caller that
    wrote rows with ``sync_search=False`` calls this once per batch). A
    failure, the connection's included, is logged and never raised: the rows
    it indexes have already landed."""
    try:
        with get_conn() as conn:
            _rebuild_chat_search_row(conn, chat_id)
            conn.commit()
    except psycopg.Error as e:
        _warn_rebuild_failed(chat_id, e)


# --- Chat CRUD ---


def create_chat(chat_id: str, user_sub: str, agent: str, permission_mode: str = ASK_MODE, model: str = "", execution_path: str = "", source_type: str = "chat", execution_mode: str = "", origin: str = "dashboard", work_cwd: str = "", parent_chat_id: str = "", project_id: str = "", delegate_role: str = "", title: str = "", checks: str = "") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO chats (id, user_sub, agent, title, session_id, permission_mode, model, execution_path, source_type, execution_mode, origin, work_cwd, parent_chat_id, project_id, delegate_role, checks, created_at, updated_at)
               VALUES (%s,%s,%s,%s,NULL,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (chat_id, user_sub, agent, title, permission_mode, model, execution_path, source_type, execution_mode, origin, work_cwd, parent_chat_id, project_id, delegate_role, checks or "", now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM chats WHERE id=%s", (chat_id,)).fetchone()
        return dict(row)


def get_chat(chat_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM chats WHERE id=%s", (chat_id,)).fetchone()
        return dict(row) if row else None


def get_chats_by_ids(chat_ids: list[str]) -> dict[str, dict]:
    """``chat_id → row`` for the ids that exist, one query. The Active-now
    seed reads every live id this way instead of one ``get_chat`` per id
    (``api/agents/chats.py`` ``_active_rows``). An empty list answers ``{}``
    with no query."""
    ids = list(dict.fromkeys(c for c in chat_ids if c))
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chats WHERE id = ANY(%s)", (ids,),
        ).fetchall()
        return {r["id"]: dict(r) for r in rows}


def mark_chat_read(chat_id: str, owner_identity: str) -> None:
    """Upsert the read marker for a chat under its history-owner identity
    (real user_sub, or ``agent::<slug>`` for shared-only chats)."""
    if not chat_id or not owner_identity:
        return
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO chat_reads (chat_id, user_sub, last_read_at)
               VALUES (%s, %s, %s)
               ON CONFLICT (chat_id, user_sub)
               DO UPDATE SET last_read_at = EXCLUDED.last_read_at""",
            (chat_id, owner_identity, now),
        )
        conn.commit()


def list_chats_by_parent(parent_chat_id: str, limit: int = 50) -> list[dict]:
    """Worker chats spawned by this chat via delegate(surface="chat") — any
    agent, any owner (lineage IS the authority: the parent chat drove them)."""
    if not parent_chat_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chats WHERE parent_chat_id=%s "
            "ORDER BY updated_at DESC LIMIT %s",
            (parent_chat_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def list_chats_by_project(project_id: str, limit: int = 100) -> list[dict]:
    """All chats stamped with this delegation project slug — orchestrator plus
    worker lanes, across agents/owners; the caller filters visibility per row."""
    if not project_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chats WHERE project_id=%s "
            "ORDER BY updated_at DESC LIMIT %s",
            (project_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_turn_aborted(chat_id: str, graceful: bool = False) -> bool:
    """A person stopped the chat's turn: the one writer that sets the two
    flags. ``last_turn_aborted`` tells the next turn its last one was cut and
    a run that its lane was interrupted; ``graceful`` says the engine kept the
    partial turn itself, so the next turn is not told again. A write that
    clears them (a turn's or a round's start) is ``update_chat``'s."""
    return update_chat(chat_id, last_turn_aborted=True, last_abort_graceful=graceful)


def update_chat(chat_id: str, **fields: Any) -> bool:
    allowed = {"title", "session_id", "permission_mode", "model", "execution_path", "execution_target", "total_cost", "context_used", "context_max", "cache_read", "cache_write", "output_tokens", "last_turn_aborted", "last_abort_graceful", "codex_thread_id", "thread_goal", "pending_history_seed", "execution_mode", "title_generated", "tui_theme", "last_response_at", "parent_chat_id", "project_id", "delegate_role", "checks", "engine_cost_total", "engine_cost_session_id", "external_identity_id"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    sql = f"UPDATE chats SET {', '.join(f'{k}=%s' for k in updates)} WHERE id=%s"
    values = list(updates.values()) + [chat_id]
    with get_conn() as conn:
        cur = conn.execute(sql, values)
        conn.commit()
        # Sync search index when title changes
        if "title" in fields:
            try:
                _rebuild_chat_search_row(conn, chat_id)
                conn.commit()
            except psycopg.Error:
                # A stale FTS row keeps matching the old title until the next
                # rebuild — recoverable, but worth a trace instead of silence.
                logger.warning("chat_search rebuild failed for %s", chat_id,
                               exc_info=True)
        return cur.rowcount > 0


def rebind_chat_for_engine_switch(
    chat_id: str,
    new_path: str,
    new_model: str,
    expected_old_path: str,
    expected_session_id: str | None,
    pending_seed: str,
) -> bool:
    """Flip ONE chat to a different execution engine — the cross-engine
    resume rebind (WS ``switch_engine``).

    Compare-and-swap: the WHERE clause re-asserts the exact (execution_path,
    session_id) pair the handler's gates observed, so a concurrent warmup /
    dead-session adopt that re-bound the row between gate-check and commit
    makes this a clean no-op (rowcount 0 → the op is denied, never half
    applied). Shape mirrors ``remote_store.rebind_chat_to_target`` (the
    move's reseed rebind) minus the new pin — an engine switch does NOT move
    machines — plus the engine/model flip. ``pending_seed`` is ``'engine_switch:<old_path>'`` for
    CLI targets and ``''`` for direct-llm (which never consumes seeds and
    rebuilds full DB history every turn)."""
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE chats
                  SET execution_path = %s, model = %s, session_id = NULL,
                      codex_thread_id = NULL, last_turn_aborted = FALSE,
                      last_abort_graceful = FALSE, context_used = 0,
                      pending_history_seed = %s, updated_at = %s
                WHERE id = %s AND execution_path = %s
                  AND session_id IS NOT DISTINCT FROM %s""",
            (new_path, new_model, pending_seed,
             datetime.now(timezone.utc).isoformat(), chat_id,
             expected_old_path, expected_session_id),
        )
        conn.commit()
        return cur.rowcount > 0


def claim_pending_history_seed(chat_id: str) -> str:
    """Atomically claim-and-clear the chat's pending history-seed reason.

    Returns the reason payload ('machine_removed:<name>' / 'retention') or ''
    when nothing is pending. Single UPDATE..FROM..FOR UPDATE statement so two
    concurrent turns (e.g. a server turn racing a user turn) can never both
    inject the digest — exactly one caller gets a non-empty return.
    """
    with get_conn() as conn:
        row = conn.execute(
            """UPDATE chats c SET pending_history_seed = ''
               FROM (SELECT id, pending_history_seed FROM chats
                      WHERE id = %s FOR UPDATE) old
               WHERE c.id = old.id AND old.pending_history_seed <> ''
               RETURNING old.pending_history_seed""",
            (chat_id,),
        ).fetchone()
        conn.commit()
        return row["pending_history_seed"] if row else ""


def claim_title_generation(chat_id: str) -> tuple[bool, str | None]:
    """Atomically claim the one-time LLM chat-title upgrade.

    Returns ``(True, pre_claim_title)`` for exactly ONE caller — the first to
    flip ``title_generated`` FALSE→TRUE — and ``(False, None)`` for every
    subsequent call. This is the once-only guard for
    ``services/title_generator.py``: the headless pump may fire at the
    text/tool thresholds AND again at turn-end, the interactive funnel fires
    from batch counters + timer + turn-complete, and a later turn could fire
    again — all funnel here and only the winner generates a title. The
    returned title is the snapshot the winner must CAS against on its final
    write (``update_chat_title_cas``), so a manual rename landing AFTER the
    claim always beats the generated title. Single UPDATE..FROM..FOR UPDATE
    (mirrors ``claim_pending_history_seed``) so concurrent callers can't both win.
    """
    with get_conn() as conn:
        row = conn.execute(
            """UPDATE chats c SET title_generated = TRUE
               FROM (SELECT id, title_generated, title FROM chats
                      WHERE id = %s FOR UPDATE) old
               WHERE c.id = old.id AND old.title_generated = FALSE
               RETURNING old.title""",
            (chat_id,),
        ).fetchone()
        conn.commit()
        if row is None:
            return False, None
        return True, row["title"]


def release_title_claim(chat_id: str, expected_title: str | None) -> bool:
    """Give back a title claim whose generation failed, so a later turn can
    try again (``services/title_generator.py`` bounds the attempts). ONE
    statement reads the flag and the title: only while the flag is still
    set and the title is still the claim-time one. A rename sets both (the
    flag and a new title), so a chat a person renamed is never re-armed."""
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE chats SET title_generated = FALSE
                WHERE id=%s AND title_generated
                  AND title IS NOT DISTINCT FROM %s""",
            (chat_id, expected_title),
        )
        conn.commit()
        return cur.rowcount > 0


def set_chat_title_if_unset(chat_id: str, title: str) -> bool:
    """The deterministic first-message title: ONE conditional write, so a
    rename that landed meanwhile (a REST rename, the LLM upgrade) wins over
    it. Returns whether the row was written; the FTS row is rebuilt only on
    an actual write."""
    if not title:
        return False
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE chats SET title=%s, updated_at=%s "
            "WHERE id=%s AND (title IS NULL OR title='')",
            (title, now, chat_id),
        )
        conn.commit()
        if cur.rowcount > 0:
            try:
                _rebuild_chat_search_row(conn, chat_id)
                conn.commit()
            except psycopg.Error:
                logger.warning("chat_search rebuild failed for %s", chat_id,
                               exc_info=True)
        return cur.rowcount > 0


def update_chat_title_cas(chat_id: str, new_title: str,
                          expected_title: str | None) -> bool:
    """Conditional title write for the LLM upgrade's final step.

    Succeeds only while the title is still exactly the claim-time snapshot
    (NULL-safe compare) — a manual rename that landed between the claim and
    this write wins, and the generated title is discarded. Returns whether
    the row was written; the FTS row is rebuilt only on an actual write.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """UPDATE chats SET title=%s, updated_at=%s
                WHERE id=%s AND title IS NOT DISTINCT FROM %s""",
            (new_title, now, chat_id, expected_title),
        )
        conn.commit()
        if cur.rowcount == 0:
            return False
        try:
            _rebuild_chat_search_row(conn, chat_id)
            conn.commit()
        except psycopg.Error:
            logger.warning("chat_search rebuild failed for %s", chat_id,
                           exc_info=True)
        return True


def get_chat_by_session(session_id: str) -> dict | None:
    """Reverse lookup: find the most recent chat for a session_id."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM chats WHERE session_id=%s ORDER BY updated_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None


def chat_ids_of_session(session_id: str, limit: int = 2) -> list[str]:
    """The ids of the chats whose row names ``session_id``, at most
    ``limit``: no index makes the id unique, so a reader that needs the one
    chat of a session counts them (``person_render``)."""
    with get_conn() as conn:
        rows = conn.execute("SELECT id FROM chats WHERE session_id=%s LIMIT %s",
                            (session_id, limit)).fetchall()
    return [r["id"] for r in rows]


def models_of_sessions(session_ids: list[str]) -> dict[str, str]:
    """``get_chat_by_session``'s model for many sessions in one query: each
    session's newest chat's model, an absent key for a session with no chat."""
    if not session_ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT DISTINCT ON (session_id) session_id, model FROM chats
                WHERE session_id = ANY(%s) ORDER BY session_id, updated_at DESC""",
            (list(session_ids),),
        ).fetchall()
    return {r["session_id"]: r["model"] or "" for r in rows}


def delete_chat(chat_id: str, *, untouched_before: str = "",
                with_reply_reports: bool = False) -> bool:
    """One chat's rows (``delete_chat_bound``): True when they went. Its
    cache-owned media copies stay: a caller that removes a chat for good goes
    through ``services/agents/chat_removal``, which removes them too."""
    return delete_chat_bound(chat_id, untouched_before=untouched_before,
                             with_reply_reports=with_reply_reports)[0]


def delete_chat_bound(chat_id: str, *, untouched_before: str = "",
                      with_reply_reports: bool = False) -> tuple[bool, str, list[dict]]:
    """One chat's rows, the session id the row named as it went (read by the
    delete itself, so no bind lands between them), and the chat's
    cache-owned media rows, whose copies the caller removes
    (``services/agents/chat_removal.delete_rows``; storage opens no file).
    ``untouched_before`` (the retention sweep) leaves a chat touched at or
    after it wholly as it is, answering ``(False, "", [])``: the row is
    locked and read first, so a person who reopened the chat since the
    sweep's query loses nothing of it. ``with_reply_reports`` takes the
    chat's reports in the same transaction: their ``chat_id`` is ``ON DELETE
    SET NULL``, so after the row they could no longer be found."""
    # The proxy-cache media rows, read before the chat row (and its
    # media_tokens, via CASCADE) disappear. In-place agent-tree files are NOT
    # cache_owned and are left untouched.
    cache = get_cache_owned_media_for_chat(chat_id)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT project_id, updated_at FROM chats WHERE id=%s FOR UPDATE", (chat_id,),
        ).fetchone()
        project_id = (row["project_id"] or "") if row else ""
        if untouched_before and (row is None or row["updated_at"] >= untouched_before):
            conn.commit()
            return False, "", []
        if with_reply_reports:
            from storage import db_reply_reports
            db_reply_reports.delete_for_chat(chat_id, conn=conn)
        gone = conn.execute("DELETE FROM chats WHERE id=%s RETURNING session_id", (chat_id,)).fetchone()
        conn.execute("DELETE FROM chat_search WHERE chat_id=%s", (chat_id,))
        from storage.mcp import tool_job_store
        tool_job_store.remove_for_chat(chat_id, conn=conn)
        conn.execute("DELETE FROM chat_reads WHERE chat_id=%s", (chat_id,))
        # Scoped Dock pins die with their scope: the chat's own pin always;
        # the project's pin when this was the LAST chat of that project. The
        # workspace .html files stay (user artifacts), as with every unpin.
        conn.execute(
            "DELETE FROM pinned_apps WHERE scope_chat_id=%s", (chat_id,),
        )
        if project_id:
            remaining = conn.execute(
                "SELECT COUNT(*) AS c FROM chats WHERE project_id=%s",
                (project_id,),
            ).fetchone()["c"]
            if not remaining:
                conn.execute(
                    "DELETE FROM pinned_apps WHERE scope_project_id=%s",
                    (project_id,),
                )
        conn.commit()
    if gone is None:
        return False, "", []
    return True, gone.get("session_id") or "", cache


def add_chat_message(chat_id: str, role: str, content: str = "",
                     event_type: str = "", event_data: str = "",
                     author_sub: str = "", *, sync_search: bool = True,
                     touch_chat: bool = True) -> int:
    """Persist one chat message. ``author_sub`` is the REAL sender's user_sub —
    set for Shared-only chats (where the chat row owner is a synthetic
    ``agent::{slug}``) so each message keeps its true attribution. Empty for
    single-owner chats (owner == sender) and assistant/event rows.

    ``sync_search=False`` skips the search-row rebuild (O(chat) work): a
    caller writing many rows rebuilds once with ``rebuild_chat_search``.
    ``touch_chat=False`` leaves the chat's place in the list: a line the
    platform writes into many chats at once moves none of them up."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        row_id = add_chat_message_on(conn, chat_id, role, content, event_type, event_data,
                                     author_sub, now=now)
        conn.commit()
        # Also touch the chat's updated_at
        if touch_chat:
            conn.execute("UPDATE chats SET updated_at=%s WHERE id=%s", (now, chat_id))
            conn.commit()
        # Task-run chats are created untitled by the scheduler; stamp the
        # deterministic title from the first prompt here — the chat layer's
        # send-time titling never runs for scheduler-driven chats. First
        # message only (non-empty titles are never overwritten).
        if role == _ROLE_USER and content and session_kind.is_task_chat_id(chat_id):
            _stamp_task_title(conn, chat_id, content)
            conn.commit()
        # Sync search index for user/assistant text messages
        if sync_search and role in _SEARCHED_ROLES and content:
            try:
                _rebuild_chat_search_row(conn, chat_id)
                conn.commit()
            except psycopg.Error as e:
                conn.rollback()
                _warn_rebuild_failed(chat_id, e)  # the row itself is committed
        return row_id


def _stamp_task_title(conn, chat_id: str, first_prompt: str) -> None:
    """The deterministic title of a scheduler-driven task chat, from its first
    prompt (never overwrites a title, so a chat given a name keeps it; a
    prompt with nothing a person wrote stamps nothing). Runs inside a
    savepoint: its failure never costs the rows it rides with."""
    try:
        with conn.transaction():
            title_row = conn.execute(
                "SELECT title FROM chats WHERE id=%s", (chat_id,),
            ).fetchone()
            if title_row is None or (title_row["title"] or "").strip():
                return
            from storage.chat.chat_titles import title_from_prompt
            title = title_from_prompt(first_prompt)
            if title:
                conn.execute(
                    "UPDATE chats SET title=%s WHERE id=%s",
                    (title, chat_id),
                )
    except psycopg.Error:
        logger.debug("task title stamp failed for %s", chat_id, exc_info=True)


def _row_refused(exc: Exception) -> bool:
    """A failure one row can cause: a value the database refuses (a NUL byte
    is refused by the client with no SQLSTATE, a lone surrogate cannot be
    encoded at all) or a constraint the row breaks. Never the connection,
    the pool, a cancel or the commit, whose outcome may be unknown, and never
    a deleted chat, whose foreign key every row breaks alike."""
    if isinstance(exc, (psycopg.DataError, UnicodeEncodeError)):
        return True
    return (isinstance(exc, psycopg.IntegrityError)
            and not isinstance(exc, psycopg.errors.ForeignKeyViolation))


def add_chat_message_on(conn, chat_id: str, role: str, content: str = "",
                        event_type: str = "", event_data: str = "", author_sub: str = "", *,
                        now: str = "") -> int:
    """The row ``add_chat_message`` writes, on ``conn`` inside the caller's
    transaction, and nothing else: the chat keeps its place in the list and
    its search row. Returns the row's id."""
    cur = conn.execute(
        """INSERT INTO chat_messages (chat_id, role, content, event_type, event_data, author_sub, created_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (chat_id, role, content, event_type, event_data, author_sub,
         now or datetime.now(timezone.utc).isoformat()),
    )
    return cur.fetchone()["id"]


def add_chat_messages_batch(chat_id: str,
                            rows: list[tuple[str, str, str, str]], *,
                            ids: list[int] | None = None,
                            in_txn: Callable[[psycopg.Connection, list[int]], None] | None = None,
                            search: bool = True) -> int:
    """Persist a turn's rows, ``(role, content, event_type, event_data)``
    each, in order: one transaction for the inserts and ``updated_at``, then
    ONE search-row rebuild for the lot (not one per text row). When the
    insert transaction fails on a row the database refuses, it is rolled
    back and the rows go in one by one, so a bad row costs only itself. A
    connection or pool failure before the commit sends the batch once more
    (nothing was committed; a cancel or a server shutdown is the server's
    answer and is not); any other failure is raised, with nothing written
    again. Returns the last inserted id (0 when nothing landed).

    ``ids`` receives each row's id in order (0 for a row refused one by
    one). ``in_txn(conn, ids)`` runs inside the insert transaction before its
    commit, so what it writes lands with the rows or not at all; after the
    rows one by one it runs in a transaction of its own. ``search=False``
    leaves the search row to a later rebuild (a turn's checkpoint)."""
    if not rows:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    needs_search = any(role in _SEARCHED_ROLES and content
                       for role, content, _t, _d in rows)
    first_prompt = next((content for role, content, _t, _d in rows
                         if role == _ROLE_USER and content), "")
    committing = False

    written: list[int] = []

    def _write() -> int:
        nonlocal committing
        written.clear()
        with get_conn() as conn:
            for role, content, event_type, event_data in rows:
                written.append(conn.execute(
                    """INSERT INTO chat_messages (chat_id, role, content, event_type, event_data, author_sub, created_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (chat_id, role, content or "", event_type or "",
                     event_data or "", "", now),
                ).fetchone()["id"])
            conn.execute("UPDATE chats SET updated_at=%s WHERE id=%s", (now, chat_id))
            if first_prompt and session_kind.is_task_chat_id(chat_id):
                _stamp_task_title(conn, chat_id, first_prompt)
            if in_txn is not None:
                in_txn(conn, written)
            committing = True
            conn.commit()
        return written[-1]

    last_id = 0
    for attempt in (1, 2):
        try:
            last_id = _write()
            break
        except Exception as e:
            if _row_refused(e):
                logger.warning("chat %s: a %d-row batch failed (%s); writing row by row",
                               chat_id, len(rows), e)
                written[:] = _write_rows_one_by_one(chat_id, rows)
                last_id = max(written, default=0)
                if in_txn is not None:
                    with get_conn() as conn:
                        in_txn(conn, written)
                        conn.commit()
                break
            if (committing or attempt == 2
                    or not isinstance(e, (psycopg.OperationalError, psycopg.InterfaceError))
                    or isinstance(e, (psycopg.errors.QueryCanceled,
                                      psycopg.errors.AdminShutdown))):
                raise
            logger.warning("chat %s: a %d-row batch failed before its commit (%s); "
                           "sending it once more", chat_id, len(rows), e)
    if ids is not None:
        ids[:] = written
    if needs_search and search:
        rebuild_chat_search(chat_id)
    return last_id


def _write_rows_one_by_one(chat_id: str, rows: list[tuple[str, str, str, str]]) -> list[int]:
    """Each row in its own transaction; a refused row's id is 0."""
    written: list[int] = []
    for role, content, event_type, event_data in rows:
        try:
            written.append(add_chat_message(chat_id, role, content or "",
                                            event_type=event_type or "",
                                            event_data=event_data or "",
                                            sync_search=False))
        except (psycopg.Error, ValueError) as row_err:
            written.append(0)
            logger.warning("chat %s: a %s row was refused: %s",
                           chat_id, role, row_err)
    return written


def update_chat_message_event_data(chat_id: str, message_id: int, event_data: str) -> None:
    """Rewrite one event row's payload in place (a block a turn saved early
    and changed afterwards). Event rows are not in the search row."""
    with get_conn() as conn:
        conn.execute("UPDATE chat_messages SET event_data=%s WHERE id=%s AND chat_id=%s",
                     (event_data, message_id, chat_id))
        conn.commit()


def get_chat_messages(chat_id: str, limit: int = 500, *, before_id: int | None = None) -> list[dict]:
    """Newest ``limit`` rows in chronological order.

    With ``before_id`` set, the newest ``limit`` rows OLDER than that id — the
    scroll-back cursor for the lazy-loading chat view (``id`` is the monotonic
    SERIAL PK). DESC + reverse: a windowed view must lose its OLDEST rows, never
    the newest — the old ASC LIMIT silently hid every turn past the cap, surfacing
    as "the chat lost its recent messages after a reload".
    """
    with get_conn() as conn:
        if before_id is None:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE chat_id=%s ORDER BY id DESC LIMIT %s",
                (chat_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE chat_id=%s AND id<%s ORDER BY id DESC LIMIT %s",
                (chat_id, before_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]


def get_chat_messages_page(
    chat_id: str, limit: int, before_id: int | None = None,
) -> tuple[list[dict], bool]:
    """A paged window for the lazy-loading chat view: the newest ``limit`` rows
    (older than ``before_id`` when scrolling back) plus ``has_more`` — whether
    still-older rows exist. Fetches ``limit + 1`` and drops the single oldest
    extra (rows are chronological), so ``has_more`` costs no separate COUNT."""
    rows = get_chat_messages(chat_id, limit + 1, before_id=before_id)
    has_more = len(rows) > limit
    if has_more:
        rows = rows[1:]  # drop the oldest extra; keep the newest `limit`
    return rows, has_more


def get_chat_messages_since(floors: dict[str, int], *, bare_events: bool = False) -> list[dict]:
    """The rows of several chats above a per-chat floor, ascending by id:
    the task chat's delta (``ws/dashboard_chat_resume.py``), a lane's round.
    One query with each chat's own floor (a sibling run at floor 0 fetches
    its rows alone, not every chat's since id 0). ``bare_events``: what was
    said, and an event row with no data (a tool's may hold 50,000
    characters). An empty map answers ``[]`` with no query."""
    floors = {c: int(f) for c, f in floors.items() if c}
    if not floors:
        return []
    columns = ("m.id, m.chat_id, m.role, m.content, m.event_type, "
               "CASE WHEN m.role = 'event' THEN '' ELSE m.event_data END AS event_data") if bare_events else "m.*"
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT {columns} FROM chat_messages m
               JOIN unnest(%s::text[], %s::bigint[]) AS f(chat_id, floor)
                 ON m.chat_id = f.chat_id AND m.id > f.floor
               ORDER BY m.id""",
            (list(floors), list(floors.values())),
        ).fetchall()
    return [dict(r) for r in rows]


def get_last_chat_message_id(chat_id: str) -> int:
    """Highest message id in a chat (0 if empty). The pump records this at a turn
    boundary as an id-based cutoff so a *windowed* resume can still withhold the
    in-flight tail (a row COUNT can't index a 50-row window)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(id) AS m FROM chat_messages WHERE chat_id=%s", (chat_id,),
        ).fetchone()
    return int(row["m"]) if row and row["m"] is not None else 0


def last_message_before(chat_id: str, at: str) -> int:
    """The id of the chat's last row written before ``at`` (an ISO time):
    with none, the id below its first row, 0 for an empty chat."""
    with get_conn() as conn:
        row = conn.execute(
            """SELECT MAX(id) FILTER (WHERE created_at < %s) AS before, MIN(id) AS first
               FROM chat_messages WHERE chat_id=%s""", (at, chat_id),
        ).fetchone()
    if row is None or row["first"] is None:
        return 0
    return int(row["before"] if row["before"] is not None else row["first"] - 1)


def get_last_user_message_text(chat_id: str, *, with_text: bool = False, role: str = _ROLE_USER) -> str:
    """``content`` of the most recent user message ('' if none), by role, how
    many rows ever came after it. ``with_text``: the newest one that has
    text past its whitespace (a photo with no words is passed over).
    ``role``: the newest row of another role instead (``"assistant"``, the
    result a check reads)."""
    text = r" AND content ~ '\S'" if with_text else ""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT content FROM chat_messages WHERE chat_id=%s AND role=%s" + text +
            " ORDER BY id DESC LIMIT 1",
            (chat_id, role),
        ).fetchone()
    return (row["content"] or "") if row else ""


def get_last_user_message_author(chat_id: str) -> str:
    """``author_sub`` of the most recent user message ('' if none/unset).

    Shared-only chats use this to detect a change of hands: when the
    current sender differs from the previous author, the turn gets a
    speaker-transition note so the agent doesn't attribute the earlier
    conversation to the new sender.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT author_sub FROM chat_messages WHERE chat_id=%s AND role='user' "
            "ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
    return (row["author_sub"] or "") if row else ""


def delete_message_ranges_in(conn: psycopg.Connection, chat_id: str,
                             ranges: list[tuple[int, int]]) -> int:
    """Delete, inside the caller's transaction, the assistant and event rows
    of ``chat_id`` whose id falls in one of ``ranges`` (each ``(after,
    upto)``: above ``after``, at most ``upto``), user rows kept: a card a later
    write replaces (``delete_chat_message_ranges``). The search row follows
    when anything went. Returns the rows deleted."""
    deleted = 0
    for after, upto in ranges:
        cur = conn.execute(
            "DELETE FROM chat_messages WHERE chat_id=%s AND id > %s AND id <= %s "
            "AND role <> %s",
            (chat_id, after, upto, _ROLE_USER),
        )
        deleted += cur.rowcount or 0
    if deleted:
        _rebuild_chat_search_row(conn, chat_id)
    return deleted


def chat_rows_in_ranges(chat_id: str, ranges: list[tuple[int, int]]) -> list[dict]:
    """The assistant and event rows of ``chat_id`` whose id falls in one of
    ``ranges`` (each ``(after, upto)``, as ``delete_message_ranges_in`` reads
    them), in id order: the blocks a turn saved early, which its replay after
    a restart must not write again."""
    rows: dict[int, dict] = {}
    with get_conn() as conn:
        for after, upto in ranges:
            for row in conn.execute(
                "SELECT id, role, content, event_type, event_data FROM chat_messages "
                "WHERE chat_id=%s AND id > %s AND id <= %s AND role <> %s ORDER BY id",
                (chat_id, after, upto, _ROLE_USER),
            ).fetchall():
                rows[row["id"]] = dict(row)
    return [rows[i] for i in sorted(rows)]


def delete_chat_message_ranges(chat_id: str, ranges: list[tuple[int, int]]) -> int:
    """``delete_message_ranges_in`` in a transaction of its own."""
    if not ranges:
        return 0
    with get_conn() as conn:
        deleted = delete_message_ranges_in(conn, chat_id, ranges)
        conn.commit()
    return deleted


def accept_chat_inputs(chat_id: str, rows: list[dict]) -> list[int]:
    """The turn accepted ``rows``: one transaction deletes their queue rows
    (a steered message was never queued: no row to delete) and inserts one
    user message per row, in order, its ``event_data`` carrying the
    ``queue_id`` with the attachment meta and its ``author_sub`` kept.
    Returns the message ids. ``rows``: ``{queue_id, text, event_data (a
    JSON string, "" for none), author_sub}`` each, and ``notice``, an
    ``(event_type, event_data)`` event row written right after that
    message's row, when it has one."""
    if not rows:
        return []
    now = datetime.now(timezone.utc).isoformat()
    ids: list[int] = []
    with get_conn() as conn:
        for r in rows:
            qid = r.get("queue_id") or ""
            if qid:
                conn.execute(
                    "DELETE FROM chat_input_queue WHERE chat_id=%s AND queue_id=%s",
                    (chat_id, qid),
                )
            meta = json.loads(r["event_data"]) if r.get("event_data") else {}
            if qid:
                meta["queue_id"] = qid
            ids.append(conn.execute(
                """INSERT INTO chat_messages (chat_id, role, content, event_type, event_data, author_sub, created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (chat_id, _ROLE_USER, r.get("text") or "", "",
                 json.dumps(meta) if meta else "", r.get("author_sub") or "", now),
            ).fetchone()["id"])
            if r.get("notice"):
                event_type, event_data = r["notice"]
                conn.execute(
                    """INSERT INTO chat_messages (chat_id, role, content, event_type, event_data, author_sub, created_at)
                       VALUES (%s,'event','',%s,%s,'',%s)""",
                    (chat_id, event_type, event_data, now),
                )
        conn.execute("UPDATE chats SET updated_at=%s WHERE id=%s", (now, chat_id))
        first = next((r.get("text") for r in rows if r.get("text")), "")
        if first and session_kind.is_task_chat_id(chat_id):
            _stamp_task_title(conn, chat_id, first)
        conn.commit()
        if any(r.get("text") for r in rows):
            try:
                _rebuild_chat_search_row(conn, chat_id)
                conn.commit()
            except psycopg.Error as e:
                conn.rollback()
                _warn_rebuild_failed(chat_id, e)
    return ids


def list_tool_names(chat_id: str) -> list[str]:
    """Distinct tool names a chat ran, in first-use order — the persisted
    tool blocks (``event_type='tool'``; the phone call log's audit trail).
    Same TEXT-column caution as ``get_last_todo_snapshot``: parse in Python."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT event_data FROM chat_messages "
            "WHERE chat_id=%s AND event_type='tool' ORDER BY id",
            (chat_id,),
        ).fetchall()
    names: list[str] = []
    for row in rows:
        try:
            name = json.loads(row["event_data"] or "{}").get("name") or ""
        except (ValueError, TypeError, AttributeError):
            continue
        if name and name not in names:
            names.append(str(name))
    return names


def get_last_todo_snapshot(chat_id: str, tool_name: str) -> list[dict]:
    """The most recent checklist snapshot in a chat, for the idle-reload panel
    restore — searched over FULL history so it is independent of the loaded
    message window. ``tool_name`` is the persisted block name every engine's
    snapshot carries (``core/events/tool_roles.TODO_SNAPSHOT`` — the caller
    resolves it; a SQL literal reads no descriptor): native checklist rows AND
    the synthesized snapshots of Codex's ``update_plan`` and the CLI's
    ``TaskCreate`` / ``TaskUpdate`` family are all stored under it.

    ``event_data`` is TEXT and ``''`` on most rows, so a blind ``::jsonb`` cast can
    throw (Postgres doesn't guarantee predicate short-circuit) — prefilter with a
    LIKE that can't trip a cast (the default ``json.dumps`` separators are
    load-bearing: ``"name": "<tool>"``), then parse in Python.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT event_data FROM chat_messages "
            "WHERE chat_id=%s AND event_type='tool' AND event_data LIKE %s "
            "ORDER BY id DESC LIMIT 1",
            (chat_id, f'%"name": {json.dumps(tool_name)}%'),
        ).fetchone()
    if not row or not row["event_data"]:
        return []
    try:
        todos = json.loads(row["event_data"]).get("tool_input", {}).get("todos", [])
        return todos if isinstance(todos, list) else []
    except (ValueError, TypeError, AttributeError):
        return []


def get_cost_rows(chat_ids: list[str], turn_type: str, fee_type: str) -> tuple[dict | None, list[dict]]:
    """The cost gauge's rows over the chats' FULL history, whatever window a
    view loaded: the newest ``turn_type`` row's data (None without one, or
    when it does not read) and every readable ``fee_type`` row's, in id order.
    The types are the wire's (the caller resolves them, a SQL literal reads
    no descriptor). One scan of the chats' own rows: the CTE is materialized
    because a plain ``ORDER BY id DESC LIMIT 1`` lets the planner walk the
    primary key back through every chat's newer rows."""
    def _data(raw: str | None) -> dict | None:
        try:
            data = json.loads(raw or "")
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    with get_conn() as conn:
        rows = conn.execute(
            "WITH r AS MATERIALIZED (SELECT id, event_type, event_data FROM chat_messages "
            "WHERE chat_id = ANY(%s) AND event_type = ANY(%s)) "
            "SELECT event_type, event_data FROM r WHERE event_type = %s "
            "OR id = (SELECT MAX(id) FROM r WHERE event_type = %s) ORDER BY id",
            (list(chat_ids), [turn_type, fee_type], fee_type, turn_type),
        ).fetchall()
    turn = next((r for r in rows if r["event_type"] == turn_type), None)
    return (_data(turn["event_data"]) if turn else None,
            [d for r in rows if r["event_type"] == fee_type and (d := _data(r["event_data"])) is not None])


def get_chat_message_count(chat_id: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM chat_messages WHERE chat_id=%s",
            (chat_id,),
        ).fetchone()
        return row["cnt"] if row else 0


def touch_chat(chat_id: str) -> None:
    """Bump ``updated_at`` only — sidebar recency for a chat mid-turn.

    ``update_chat`` refuses empty field sets (and every allowed field carries
    semantics we must not disturb mid-turn), so the pump's throttled activity
    touch gets its own single-column write.
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE chats SET updated_at=%s WHERE id=%s",
            (datetime.now(timezone.utc).isoformat(), chat_id),
        )
        conn.commit()

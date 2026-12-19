"""The sidebar's lists of chats: a person's chats and task runs page by page, the
unread finished ones, and the full-text search over both (the query's words, the
tsquery, the row and order rules the lists share).

Part of the ``storage.database`` facade through ``storage.chat.db_chats``; import names from
``storage.database`` rather than this module directly. All functions are synchronous.
"""

import logging
from typing import Any

import psycopg

from core.session import session_kind
from storage.chat import chat_pins
from storage.chat.schema import SEARCH_CONFIG, sigma_folded
from storage.chat.search_anchor import stamp_match_anchors
from storage.pg import get_conn

logger = logging.getLogger("db_chats")


# The longest query text the searches parse: a longer paste is cut, not
# refused.
SEARCH_QUERY_MAX = 200


def _tsquery_lexeme(lexeme: str, weight: str = "") -> str:
    """One lexeme as a quoted tsquery operand with prefix matching: inside the
    quotes a quote is doubled and a backslash escaped, so any lexeme the
    parser yields (a path, an address, an email) stays one operand.
    ``weight`` holds it to the vector's lexemes of that weight."""
    return "'" + lexeme.replace("\\", "\\\\").replace("'", "''") + "':*" + weight


def _query_words(conn, query: str) -> list[tuple[str, list[str]]]:
    """The query as the index reads text: each word made into lexemes by the
    same ``to_tsvector`` as ``chat_search.search_vector`` (``SEARCH_CONFIG``,
    its final sigma folded), so accents and capitals fall away (``ts_debug``
    would stop at the ``unaccent`` filter and keep a capital), with the
    lexemes it yields (``_format_tsquery`` makes the tsquery: every lexeme a
    prefix, every word required). ``config.env``, ``1.8.0`` or ``chats.py``
    stay the one token the index holds; a word the parser splits
    (``dashboard_warmup``) also matches as the start of one token
    (``dashboard_warmup.py``); a stop word drops out; a query with no lexeme
    at all yields no words, and the searches answer no rows."""
    text = (query or "").strip()
    if len(text) > SEARCH_QUERY_MAX:
        # Cut at a word boundary: a word cut short would stem to something
        # that is no prefix of the indexed word.
        cut = text[:SEARCH_QUERY_MAX]
        text = cut if text[SEARCH_QUERY_MAX].isspace() else cut.rsplit(None, 1)[0] if " " in cut.strip() else cut
    words = text.split()
    if not words:
        return []
    rows = conn.execute(
        f"""SELECT w.i, l.lexeme
              FROM unnest(%s::text[]) WITH ORDINALITY AS w(word, i),
                   LATERAL unnest(to_tsvector('{SEARCH_CONFIG}', {sigma_folded("w.word")}))
                           AS l(lexeme, positions, weights)""",
        (words,),
    ).fetchall()
    by_word: dict[int, list[str]] = {}
    for r in rows:
        if r["lexeme"]:
            by_word.setdefault(r["i"], []).append(r["lexeme"])
    return [(words[i - 1], lexemes) for i, lexemes in sorted(by_word.items())]


def _format_tsquery(words: list[tuple[str, list[str]]], weight: str = "") -> str:
    """The parsed words as a tsquery, every word required; ``weight`` holds
    every operand to that weight (``B``: the chat's text, not its title)."""
    operands: list[str] = []
    for word, lexemes in words:
        parts = " & ".join(_tsquery_lexeme(lx, weight) for lx in dict.fromkeys(lexemes))
        whole = word.lower().strip(".,;:!?()[]{}<>\"'`")
        if len(lexemes) > 1 and whole and whole not in lexemes:
            parts = f"({_tsquery_lexeme(whole, weight)} | ({parts}))"
        operands.append(parts)
    return " & ".join(operands)


# The task kind's ``source_type`` spellings — what chat mode excludes and
# task mode selects (the scheduler writes ``task`` on the rows it mints).
# The ``LIKE 'task-%%'`` halves beside them keep the rows minted BEFORE the
# write (``source_type='chat'`` with a ``task-`` id) in the right list; a
# backfill that stamps those rows retires the halves.
_TASK_SOURCE_TYPES = session_kind.source_types(session_kind.TASK)


_NOT_TASK_ROW = "NOT (c.source_type = ANY(%s)) AND c.id NOT LIKE 'task-%%'"


_TASK_ROW = "(c.source_type = ANY(%s) OR c.id LIKE 'task-%%')"


# The sidebar lists' order, total: the id breaks a tie of rows written with
# one timestamp, so a cursor neither skips nor repeats a row. The cursor's
# plain bound repeats the row comparison's first column so the scan of
# idx_chats_agent_updated can start at it instead of filtering every newer
# row.
_LIST_ORDER = "c.updated_at DESC, c.id DESC"


_AFTER_CURSOR = "c.updated_at <= %s AND (c.updated_at, c.id) < (%s, %s)"


def _search_failed(kind: str, query: str, exc: Exception) -> list[dict]:
    # The type alone: a tsquery error's message would carry the query text.
    logger.warning("chat search (%s) failed for a %d-character query: %s", kind,
                   len(query or ""), type(exc).__name__)
    return []


def search_chats(user_sub: str, agent: str, query: str, limit: int = 50, *,
                 hide_agent_runs: bool = False, pinned_by: str | None = None) -> list[dict]:
    """Chats whose title or text holds every word of ``query`` (each as a
    prefix), newest first: the sidebar groups the answer by day, and a
    recent chat that names a word once must not lose its place to an old
    one that names it often.

    Chat mode only — task-run chats are excluded (a user-scoped task chat
    carries the creator's sub, so the owner filter alone would leak it here);
    task mode searches through ``search_task_chats``. ``hide_agent_runs``
    leaves out the chats that carry an agent-scope run (below the editor
    tier). ``pinned_by`` keeps only that person's pinned chats."""
    hidden = f"AND {_NO_AGENT_RUN}" if hide_agent_runs else ""
    pinned = f"AND {chat_pins.PINNED_BY}" if pinned_by is not None else ""
    with get_conn() as conn:
        try:
            words = _query_words(conn, query)
            tsquery = _format_tsquery(words)
            if not tsquery:
                return []
            rows = conn.execute(
                f"""SELECT c.* FROM chat_search s
                   JOIN chats c ON c.id = s.chat_id
                   WHERE s.user_sub = %s AND s.agent = %s
                   AND {_NOT_TASK_ROW} {hidden} {pinned}
                   AND s.search_vector @@ %s::tsquery
                   ORDER BY {_LIST_ORDER}
                   LIMIT %s""",
                (user_sub, agent, _TASK_SOURCE_TYPES,
                 *(() if pinned_by is None else (pinned_by,)), tsquery, limit),
            ).fetchall()
        except psycopg.Error as e:
            return _search_failed("chats", query, e)
        results = [dict(r) for r in rows]
        stamp_match_anchors(conn, results, tsquery, _format_tsquery(words, "B"))
        return results


_TASK_RUN_JOIN = """
      JOIN LATERAL (
           SELECT id, task_id, status, task_type, scope, created_by
             FROM task_runs
            WHERE chat_id = c.id
            ORDER BY COALESCE(started_at, '') DESC LIMIT 1
      ) tr ON TRUE
 LEFT JOIN dynamic_tasks dt ON dt.id = tr.task_id
"""


_TASK_RUN_COLS = """
       FALSE AS unread,
       tr.id AS run_id, tr.status AS run_status, tr.task_type AS run_task_type,
       tr.task_id AS task_id, tr.scope AS run_scope,
       tr.created_by AS run_created_by,
       dt.name AS task_name, dt.created_by AS task_created_by,
       dt.scope AS task_scope
"""


# The run-visibility rule of /v1/tasks/runs' user-view: agent-scoped runs for
# anyone with agent access (the API layer gates that), user-scoped runs only
# for their creator. NULL scope (legacy rows) counts as agent-scoped.
_TASK_SCOPE_COND = ("(tr.scope IS DISTINCT FROM 'user' "
                    "OR tr.created_by = %s)")


# Below the editor tier only the caller's own user-scope runs: what the agent
# does on its own behalf stays with the editors.
_OWN_TASK_COND = "(tr.scope = 'user' AND tr.created_by = %s)"


# A check's judge run (``task_kinds.CHECK``) is a step of the turn it judged,
# never a task of its own: no task list, page or search names its chat.
_NOT_A_CHECK_RUN = "tr.task_type IS DISTINCT FROM 'check'"


# A chat that carries an agent-scope run (a delegated worker in a shared
# pool): left out of a below-editor listing of that pool.
_NO_AGENT_RUN = ("NOT EXISTS (SELECT 1 FROM task_runs wr WHERE wr.chat_id = c.id "
                 "AND wr.scope IS DISTINCT FROM 'user')")


def list_task_chats(agent: str, scope_user_sub: str | None = None,
                    limit: int = 50, *, own_only: bool = False,
                    before: tuple[str, str] | None = None) -> list[dict]:
    """Task-run chats for an agent (the sidebar's task mode), newest first,
    each joined with its latest run, a check's run left out. ``scope_user_sub=None`` skips the
    user-scope filter (service callers only); ``own_only`` keeps only that
    user's own user-scope runs (below the editor tier). ``before`` is the
    last shown row's ``(updated_at, id)``: the rows after it (``_LIST_ORDER``).
    Tasks carry no unread state — every row reports ``unread=false``."""
    conditions = ["c.agent=%s", _TASK_ROW, _NOT_A_CHECK_RUN]
    params: list[Any] = [agent, _TASK_SOURCE_TYPES]
    if scope_user_sub is not None:
        conditions.append(_OWN_TASK_COND if own_only else _TASK_SCOPE_COND)
        params.append(scope_user_sub)
    if before is not None:
        conditions.append(_AFTER_CURSOR)
        params.extend((before[0], before[0], before[1]))
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT c.*, {_TASK_RUN_COLS}
                  FROM chats c {_TASK_RUN_JOIN}
                 WHERE {' AND '.join(conditions)}
              ORDER BY {_LIST_ORDER} LIMIT %s""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def search_task_chats(agent: str, query: str, scope_user_sub: str | None = None,
                      limit: int = 50, *, own_only: bool = False) -> list[dict]:
    """Task-mode FTS: task-run chats of one agent, gated by the same run rules
    as ``list_task_chats``, newest first like the chat mode. The search row's
    ``user_sub`` is the chat's synthetic owner (``task::``/creator), so
    scoping joins the run instead."""
    with get_conn() as conn:
        try:
            words = _query_words(conn, query)
            tsquery = _format_tsquery(words)
            if not tsquery:
                return []
            conditions = ["s.agent = %s", _TASK_ROW, _NOT_A_CHECK_RUN, "s.search_vector @@ %s::tsquery"]
            params: list[Any] = [agent, _TASK_SOURCE_TYPES, tsquery]
            if scope_user_sub is not None:
                conditions.append(_OWN_TASK_COND if own_only else _TASK_SCOPE_COND)
                params.append(scope_user_sub)
            params.append(limit)
            rows = conn.execute(
                f"""SELECT c.*, {_TASK_RUN_COLS}
                      FROM chat_search s
                      JOIN chats c ON c.id = s.chat_id {_TASK_RUN_JOIN}
                     WHERE {' AND '.join(conditions)}
                  ORDER BY {_LIST_ORDER}
                     LIMIT %s""",
                params,
            ).fetchall()
        except psycopg.Error as e:
            return _search_failed("tasks", query, e)
        results = [dict(r) for r in rows]
        stamp_match_anchors(conn, results, tsquery, _format_tsquery(words, "B"))
        return results


def list_chats(user_sub: str, agent: str | None = None, limit: int = 50, *,
               hide_agent_runs: bool = False,
               before: tuple[str, str] | None = None,
               pinned_by: str | None = None,
               on_agents: list[str] | None = None) -> list[dict]:
    """List a chat-history owner's chats, newest first. Each row carries a
    computed ``unread`` bool: the last assistant response landed after the
    owner identity's read marker (``chat_reads`` is keyed by the same owner
    identity as this listing, so shared-only chats clear for everyone once
    any user opens them). ``hide_agent_runs`` leaves out the chats that carry
    an agent-scope run (a shared pool's workers, below the editor tier).
    ``before`` is the last shown row's ``(updated_at, id)``: the rows after
    it in ``_LIST_ORDER``. ``pinned_by`` keeps only that person's pinned
    chats (the history's pinned view): every other condition stays, so the
    view is never more than the history. ``on_agents`` keeps the chats on
    those agents (the list of a person who holds them)."""
    # Task-run chats never list in chat mode — their single home is the
    # sidebar's task mode (list_task_chats), delegate workers included.
    conditions = ["c.user_sub=%s", _NOT_TASK_ROW]
    if hide_agent_runs:
        conditions.append(_NO_AGENT_RUN)
    params: list[Any] = [user_sub, user_sub, _TASK_SOURCE_TYPES]
    if agent:
        conditions.append("c.agent=%s")
        params.append(agent)
    if on_agents is not None:
        conditions.append("c.agent = ANY(%s)")
        params.append(on_agents)
    if before is not None:
        conditions.append(_AFTER_CURSOR)
        params.extend((before[0], before[0], before[1]))
    if pinned_by is not None:
        conditions.append(chat_pins.PINNED_BY)
        params.append(pinned_by)
    where = f"WHERE {' AND '.join(conditions)}"
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT c.*,
                       (c.last_response_at IS NOT NULL
                        AND (r.last_read_at IS NULL
                             OR c.last_response_at > r.last_read_at)) AS unread
                  FROM chats c
             LEFT JOIN chat_reads r ON r.chat_id = c.id AND r.user_sub = %s
                {where} ORDER BY {_LIST_ORDER} LIMIT %s""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def list_unread_finished_chats(since: str, limit: int = 30) -> list[dict]:
    """Chats whose last assistant response landed after ``since`` and has not
    been opened yet — the finished-unread backfill for the cross-agent
    "Active now" widget (a finished result must stay visible until someone
    actually opens it; without this a page reload dropped it from the panel).

    Unread is judged against the chat's own history-owner identity (real
    user_sub, or ``agent::<slug>`` for shared-only chats) — the same rule as
    ``list_chats``, so a shared chat clears for everyone once any user opens
    it. Task-run chats are excluded — tasks carry no unread state anywhere
    (notifications cover completion); the widget keeps its in-session task
    rows via the client store instead. Caller applies per-row access."""
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT c.*, TRUE AS unread
                 FROM chats c
            LEFT JOIN chat_reads r ON r.chat_id = c.id AND r.user_sub = c.user_sub
                WHERE c.last_response_at IS NOT NULL
                  AND c.last_response_at > %s
                  AND {_NOT_TASK_ROW}
                  AND (r.last_read_at IS NULL OR c.last_response_at > r.last_read_at)
             ORDER BY c.last_response_at DESC LIMIT %s""",
            (since, _TASK_SOURCE_TYPES, limit),
        ).fetchall()
        return [dict(r) for r in rows]

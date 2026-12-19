"""Task-run registry and dynamic-task queries.

Part of the ``storage.database`` facade; import names from
``storage.database`` rather than this module directly. All functions are
synchronous (called via ``asyncio.to_thread`` from async code).
"""

import contextlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from auth import roles
from storage.automation import run_status
from storage.pg import get_conn


def create_run(run_id: str, task_id: str, agent: str, trigger_type: str,
               trigger_source: str | None, prompt: str,
               task_type: str | None = None,
               scope: str = "agent", created_by: str | None = None,
               spender_sub: str | None = None, role_cap: str = "") -> None:
    """Write a run row. ``spender_sub`` is its task's recorded spender
    (``core/config/spender.py``) and ``role_cap`` the role it keeps
    (``auth/providers.work_cap``), each copied as it is."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO task_runs (id, task_id, agent, trigger_type, trigger_source,
               status, prompt_preview, prompt_text, task_type, scope, created_by, spender_sub,
               role_cap)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (run_id, task_id, agent, trigger_type, trigger_source,
             run_status.PENDING, prompt[:200], prompt, task_type, scope, created_by, spender_sub,
             role_cap or ""),
        )
        conn.commit()


def update_run(run_id: str, *, output_text: str | None = None,
               error_message: str | None = None, session_id: str | None = None,
               started_at: str | None = None, completed_at: str | None = None,
               duration_ms: int | None = None, cost_usd: float | None = None,
               chat_id: str | None = None,
               background_pending: int | None = None,
               execution_target: str | None = None,
               judged_chat_id: str | None = None) -> None:
    """Write the given columns of a run, never its status: a run's status is
    written by ``create_run``, ``open_round``, ``end_run``, ``end_many`` and
    the person's turn on a finished task chat (``reopen_for_person_turn``).
    ``execution_target`` is where the run actually ran (``local`` or a
    machine id), stamped when its layer is bound; ``judged_chat_id`` the
    chat a check's run judged."""
    fields: list[tuple[str, Any]] = []
    if judged_chat_id is not None:
        fields.append(("judged_chat_id", judged_chat_id))
    if execution_target is not None:
        fields.append(("execution_target", execution_target))
    if background_pending is not None:
        fields.append(("background_pending", background_pending))
    if output_text is not None:
        fields.append(("output_text", output_text))
    if error_message is not None:
        fields.append(("error_message", error_message))
    if session_id is not None:
        fields.append(("session_id", session_id))
    if started_at is not None:
        fields.append(("started_at", started_at))
    if completed_at is not None:
        fields.append(("completed_at", completed_at))
    if duration_ms is not None:
        fields.append(("duration_ms", duration_ms))
    if cost_usd is not None:
        fields.append(("cost_usd", cost_usd))
    if chat_id is not None:
        fields.append(("chat_id", chat_id))
    if not fields:
        return

    sql = f"UPDATE task_runs SET {', '.join(f'{k}=%s' for k, _ in fields)} WHERE id=%s"
    values = [v for _, v in fields] + [run_id]
    with get_conn() as conn:
        conn.execute(sql, values)
        conn.commit()


#: The columns an end may write beside the status.
_END_COLUMNS = frozenset({
    "output_text", "error_message", "session_id", "completed_at", "duration_ms",
    "cost_usd", "chat_id", "background_pending",
})


#: A run's report to its delegator (``task_runs.report_state``): none, owed
#: since its first end, sent once (``services/scheduler/run_end.send``).
REPORT_OWED, REPORT_SENT = "owed", "sent"
#: The longest report shape kept (``report_ending``): what the send reads
#: back, never the output or the prompt.
REPORT_SHAPE_MAX = 4096


def _shape_json(shape: dict | None) -> str:
    if not shape:
        return ""
    text = json.dumps(shape, sort_keys=True, default=str)
    if len(text.encode()) > REPORT_SHAPE_MAX:
        raise ValueError(f"a report shape over {REPORT_SHAPE_MAX} bytes")
    return text


def end_run(run_id: str, status: str, *, owes_report: bool = False,
            shape: dict | None = None, **fields: Any) -> dict | None:
    """End a run still live, in one statement: of every writer that races to
    end it, one is answered with the row and the others with None. The
    answer's ``first_end`` says whether the run had not ended before (no
    ``completed_at``): a finished run a person's turn took up again ends a
    second time, and only a first end pages anybody or owes a report. Only
    the columns the caller hands in are written. ``owes_report``: the run
    has a delegator; a first end of a row that owed nothing yet writes
    ``owed`` (and ``shape``, the report's shape, when given) in the same
    statement, and the answer's ``owes`` says it did. No end clears a
    report's state. A first end handed no ``completed_at`` writes the time
    itself, so the next end of the row is never a first end."""
    if not run_status.is_terminal(status):
        raise ValueError(f"not an end: {status!r}")
    unknown = set(fields) - _END_COLUMNS
    if unknown:
        raise ValueError(f"not a column an end writes: {sorted(unknown)}")
    stamped = bool(fields.get("completed_at"))
    cols = [("status", status)] + [(k, v) for k, v in fields.items()
                                   if v is not None and (k != "completed_at" or stamped)]
    sets = ", ".join(f"{k}=%s" for k, _ in cols)
    if not stamped:
        sets += ", completed_at = CASE WHEN o.first_end THEN %s ELSE t.completed_at END"
        cols.append(("completed_at", datetime.now(timezone.utc).isoformat()))
    ending = _shape_json(shape)
    with get_conn() as conn:
        row = conn.execute(
            f"""UPDATE task_runs t SET {sets},
                       report_state = CASE WHEN o.owes THEN %s ELSE t.report_state END,
                       report_ending = CASE WHEN o.owes AND %s <> '' THEN %s ELSE t.report_ending END
                  FROM (SELECT id, (completed_at IS NULL OR completed_at = '') AS first_end,
                               ((completed_at IS NULL OR completed_at = '') AND report_state = ''
                                AND %s) AS owes
                          FROM task_runs WHERE id=%s AND status = ANY(%s) FOR UPDATE) o
                 WHERE t.id = o.id AND t.status = ANY(%s) RETURNING t.*, o.first_end, o.owes""",
            [v for _, v in cols] + [REPORT_OWED, ending, ending, bool(owes_report), run_id,
                                    sorted(run_status.LIVE), sorted(run_status.LIVE)],
        ).fetchone()
        conn.commit()
    if row is None:
        return None
    _tell_finished(run_id, status)
    return dict(row)


def write_report_shape(run_id: str, shape: dict) -> bool:
    """The shape of a report still owed, written once: refused (False) on a
    row not owed or with a shape already. A ``retire`` the frame marked
    first is kept."""
    with get_conn() as conn:
        n = conn.execute(
            """UPDATE task_runs SET report_ending = (%s::jsonb || jsonb_build_object('retire',
                     COALESCE(COALESCE(NULLIF(report_ending, ''), '{}')::jsonb -> 'retire',
                              'false'::jsonb)))::text
                WHERE id = %s AND report_state = %s
                  AND NOT (COALESCE(NULLIF(report_ending, ''), '{}')::jsonb ? 'status')""",
            (_shape_json(shape), run_id, REPORT_OWED),
        ).rowcount
        conn.commit()
    return n > 0


def mark_report_retire(run_id: str) -> bool:
    """The frame's word that its own rule would retire the run's definition
    now, on a row whose report is still owed: the send retires it then.
    False when the row owes nothing (never, or sent already): the frame
    retires it itself."""
    with get_conn() as conn:
        n = conn.execute(
            """UPDATE task_runs SET report_ending =
                      (COALESCE(NULLIF(report_ending, ''), '{}')::jsonb
                       || '{"retire": true}'::jsonb)::text
                WHERE id = %s AND report_state = %s""",
            (run_id, REPORT_OWED),
        ).rowcount
        conn.commit()
    return n > 0


def report_sent(run_id: str, *, chat_id: str = "", event_data: str = "",
                record: dict | None = None) -> dict | None:
    """The send's one transaction: the report's state ``owed`` to ``sent``
    (the compare-and-set that makes a send once), and with ``chat_id`` the
    ``delegate_result`` event row (``event_data``) and, given, the wake
    ``record``'s first store on that chat. Answers the run's row as the
    compare-and-set left it (its ``report_ending`` carries the frame's
    ``retire``) and whether the record was stored (``stored``), or None
    when the report was not owed: then nothing is written. The event row
    is written by this function's own INSERT, so that it rides the one
    transaction, beside ``db_chats.add_chat_message``, which writes an
    event row the same way: a change to one of the two needs the other."""
    from storage.chat import db_chat_wakes
    with get_conn() as conn:
        row = conn.execute(
            "UPDATE task_runs SET report_state = %s WHERE id = %s AND report_state = %s RETURNING *",
            (REPORT_SENT, run_id, REPORT_OWED),
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        stored = False
        if chat_id and event_data:
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """INSERT INTO chat_messages (chat_id, role, content, event_type, event_data,
                       author_sub, created_at) VALUES (%s, 'event', '', 'delegate_result', %s, '', %s)""",
                (chat_id, event_data, now))
            conn.execute("UPDATE chats SET updated_at = %s WHERE id = %s", (now, chat_id))
            if record is not None:
                stored = db_chat_wakes.append_record_on(conn, chat_id, record)
        conn.commit()
    return {**dict(row), "stored": stored}


def owed_runs() -> list[dict]:
    """The runs whose report is owed, oldest end first."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM task_runs WHERE report_state = %s ORDER BY COALESCE(completed_at, '')",
            (REPORT_OWED,),
        ).fetchall()
    return [dict(r) for r in rows]


def next_round_of_chat(chat_id: str, run_id: str) -> dict | None:
    """The first run of ``chat_id`` whose round opened after ``run_id``
    ended, None for none (or a run with no end)."""
    with get_conn() as conn:
        row = conn.execute(
            """SELECT t.* FROM task_runs t, task_runs o
                WHERE o.id = %s AND COALESCE(o.completed_at, '') <> ''
                  AND t.chat_id = %s AND t.id <> o.id
                  AND COALESCE(t.started_at, '') > o.completed_at
                ORDER BY t.started_at LIMIT 1""",
            (run_id, chat_id),
        ).fetchone()
    return dict(row) if row else None


def owed_reports_of_chat(chat_id: str, run_id: str) -> list[dict]:
    """The other runs of ``chat_id`` whose report is owed: ``id`` and
    ``completed_at`` each."""
    if not chat_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, completed_at FROM task_runs WHERE chat_id = %s AND id <> %s "
            "AND report_state = %s",
            (chat_id, run_id, REPORT_OWED),
        ).fetchall()
    return [dict(r) for r in rows]


def open_round(run_id: str, *, started_at: str, chat_id: str, session_id: str) -> bool:
    """A run's round opens: ``running``, its start, its chat and its session
    in one statement, on a row still live. False: the run ended meanwhile,
    and the round opens nothing."""
    with get_conn() as conn:
        n = conn.execute(
            "UPDATE task_runs SET status=%s, started_at=%s, chat_id=%s, session_id=%s "
            "WHERE id=%s AND status = ANY(%s)",
            (run_status.RUNNING, started_at, chat_id, session_id, run_id, sorted(run_status.LIVE)),
        ).rowcount
        conn.commit()
    return n > 0


def stamp_running(run_id: str, *, started_at: str) -> bool:
    """A run with no round of its own (an app's handler or step) starts:
    ``running`` and its start, on a row still live."""
    with get_conn() as conn:
        n = conn.execute(
            "UPDATE task_runs SET status=%s, started_at=%s WHERE id=%s AND status = ANY(%s)",
            (run_status.RUNNING, started_at, run_id, sorted(run_status.LIVE)),
        ).rowcount
        conn.commit()
    return n > 0


# The listeners told after a terminal write commits (the platform catalog's
# ``tasks`` feed, ``run_wait``). Every end comes here: ``end_run`` for one
# run, ``end_many`` for the nets; the vocabulary is
# ``storage/automation/run_status.py``.
_run_finished_hooks: list = []


def _tell_finished(run_id: str, status: str) -> None:
    for hook in list(_run_finished_hooks):
        with contextlib.suppress(Exception):
            hook(run_id, status)


def on_run_finished(hook) -> None:
    """Register ``hook(run_id, status)``; called after the terminal write
    commits, on the writer's thread."""
    if hook not in _run_finished_hooks:
        _run_finished_hooks.append(hook)


def list_orphaned_runs() -> list[dict]:
    """Task runs stuck in running/pending after a proxy restart (recovery)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM task_runs WHERE status = ANY(%s)", (sorted(run_status.LIVE),),
        ).fetchall()
        return [dict(r) for r in rows]


#: Why a run nothing takes up again ends at a restart, as its row and the
#: task history say it (``services/scheduler/run_recovery.RUN_CUT`` is the
#: same sentence).
RUN_CUT_REASON = "Cut short when the platform restarted"


def end_many(reason: str = RUN_CUT_REASON, exclude_ids: list[str] | None = None) -> int:
    """End the live runs nothing takes up again (the boot's and the
    shutdown's net): ``failed`` with ``reason``, but a finished run a
    person's turn took up again ends ``completed``, the word its turn's
    close writes. ``exclude_ids`` skips rows the recovery path has parked
    for re-adoption (Mode C). An app handler's run follows its delivery row,
    which survives the restart, and is never ended here. Each ended row's
    listeners are told; nobody is paged and nothing is reported. Returns the
    number of rows ended."""
    from services.scheduler import task_kinds
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            """UPDATE task_runs SET
                   status = CASE WHEN completed_at IS NULL OR completed_at = '' THEN %s ELSE %s END,
                   error_message = CASE WHEN completed_at IS NULL OR completed_at = ''
                                        THEN %s ELSE error_message END,
                   completed_at = CASE WHEN completed_at IS NULL OR completed_at = ''
                                       THEN %s ELSE completed_at END
                 WHERE status = ANY(%s) AND COALESCE(task_type, '') <> %s AND id != ALL(%s)
             RETURNING id, status""",
            (run_status.FAILED, run_status.COMPLETED, reason, now, sorted(run_status.LIVE),
             task_kinds.RUN_APP, list(exclude_ids or [])),
        ).fetchall()
        conn.commit()
    for r in rows:
        _tell_finished(r["id"], r["status"])
    return len(rows)


def delete_run(run_id: str) -> bool:
    """One run row and what hangs on it (its cascade). For a run whose
    prompt holds a forgotten person's words: a call's wrap-up."""
    with get_conn() as conn:
        n = conn.execute("DELETE FROM task_runs WHERE id = %s", (run_id,)).rowcount
        conn.commit()
        return n > 0


def get_run(run_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM task_runs WHERE id=%s", (run_id,)).fetchone()
        return dict(row) if row else None


def get_run_for_chat(chat_id: str) -> dict | None:
    """The chat's run row, for chat-level permission resolution. Covers BOTH
    id shapes: ``task-{run_id}`` chats and chat-surface delegate workers
    (plain-uuid ids with ``target_chat_id`` runs). ``scope``/``created_by``
    are stable across a multi-run worker chat, so any row serves — newest by
    start for determinism."""
    if not chat_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            """SELECT * FROM task_runs WHERE chat_id=%s
               ORDER BY COALESCE(started_at, '') DESC LIMIT 1""",
            (chat_id,),
        ).fetchone()
        return dict(row) if row else None


def get_runs_by_ids(run_ids: list[str]) -> dict[str, dict]:
    """``run_id → row`` for the ids that exist, one query; ``{}`` for an
    empty list with no query. The Active-now seed resolves the run behind
    every live task chat this way instead of one ``get_run`` per row."""
    ids = list(dict.fromkeys(r for r in run_ids if r))
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM task_runs WHERE id = ANY(%s)", (ids,),
        ).fetchall()
        return {r["id"]: dict(r) for r in rows}


def get_runs_for_chats(chat_ids: list[str]) -> dict[str, dict]:
    """``chat_id → permission-relevant run row`` (newest by start), one query.
    Listing endpoints stamp per-row mutation flags with EXACTLY the logic the
    mutation endpoints enforce (``can_mutate_chat``), so a plain chat list
    containing uuid delegate-worker chats resolves their runs here instead of
    one query per row."""
    ids = [c for c in chat_ids if c]
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT DISTINCT ON (chat_id)
                      chat_id, id, task_id, scope, created_by, status
                 FROM task_runs WHERE chat_id = ANY(%s)
                ORDER BY chat_id, COALESCE(started_at, '') DESC""",
            (ids,),
        ).fetchall()
        return {r["chat_id"]: dict(r) for r in rows}


def list_live_run_chats(task_id: str) -> list[str]:
    """chat_ids of the task's running|pending runs — the definition-rename
    broadcast targets (live rows re-label instantly; idle rows poll)."""
    if not task_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT DISTINCT chat_id FROM task_runs
                WHERE task_id=%s AND status = ANY(%s)
                  AND chat_id IS NOT NULL AND chat_id <> ''""",
            (task_id, sorted(run_status.LIVE)),
        ).fetchall()
        return [r["chat_id"] for r in rows]


def has_live_run(chat_id: str) -> bool:
    """True when ANY of the chat's runs is running or pending — the guard
    against deleting a run chat out from under a live/queued run. Deliberately
    an EXISTS over all runs, never "the latest run's status": a pending run
    has no ``started_at`` and sorts LAST on a multi-run worker chat."""
    if not chat_id:
        return False
    statuses = sorted(run_status.LIVE)
    with get_conn() as conn:
        row = conn.execute(
            """SELECT 1 AS live FROM task_runs
                WHERE chat_id=%s AND status = ANY(%s) LIMIT 1""",
            (chat_id, statuses),
        ).fetchone()
        return row is not None


def has_live_run_of_task(task_id: str) -> bool:
    """True when a run of the task is running or pending."""
    if not task_id:
        return False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 AS live FROM task_runs WHERE task_id=%s AND status = ANY(%s) LIMIT 1",
            (task_id, sorted(run_status.LIVE)),
        ).fetchone()
        return row is not None


def get_session_cost(session_id: str) -> tuple[float, int]:
    """Return (total_cost_usd, turn_count) for all runs in a session."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS total_cost, COUNT(*) AS turn_count FROM task_runs WHERE session_id=%s",
            (session_id,),
        ).fetchone()
        return (row["total_cost"], row["turn_count"]) if row else (0.0, 0)


def list_runs(limit: int = 50, offset: int = 0, agent: str | None = None,
              status: str | None = None, task_id: str | None = None,
              session_id: str | None = None, chat_id: str | None = None,
              scope_user_sub: str | None = None,
              created_by: str | None = None,
              exclude_task_type: str | None = None,
              agents_filter: list[str] | None = None,
              edge_agents_filter: list[str] | None = None,
              shared_agents: list[str] | None = None) -> list[dict]:
    """List task runs with optional scope filtering.

    scope_user_sub: when set, only returns runs where scope='agent' OR
    (scope='user' AND created_by matches). Pass None for unfiltered (admin/API key).
    created_by: explicit filter on created_by field (admin user filter dropdown).
    exclude_task_type: drop one run class from the listing (the dashboard
    excludes 'delegate' — delegations live in the chat history, not the
    Tasks page; direct task_id queries and schedules-mcp include them).
    agents_filter: restrict to these agents IN SQL (the caller's accessible
    set) — must constrain the same query that pages/counts, or LIMIT/total
    go wrong. None = unconstrained; [] = no reach, no rows.
    edge_agents_filter: extra agents a NO-USER caller may read via its
    delegation edges — agent-scope rows only (never other users' user-scope
    runs), OR-ed onto agents_filter in the same paged query. Only
    meaningful alongside agents_filter.
    shared_agents: with scope_user_sub, the agents whose agent-scope runs the
    caller sees (the editor tier, ``UserContext.sees_agent_automations``);
    None = every agent's.

    Each row carries a computed ``unread`` bool — the run chat's last response
    landed after its read marker (same rule as ``list_chats``; the marker is
    keyed by the chat's own history-owner identity, which is exactly what
    ``chat_read`` upserts for personal AND shared-only chats). Runs without a
    chat are never unread.
    """
    conditions, params = _run_conditions(
        "tr.", agent, status, scope_user_sub, created_by, exclude_task_type,
        agents_filter, edge_agents_filter, shared_agents, task_id=task_id, session_id=session_id,
    )
    if chat_id:
        conditions.append("tr.chat_id=%s")
        params.append(chat_id)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params += [limit, offset]
    # NULLS LAST keeps the order the COALESCE sort gave (a pending run has
    # no start) and lets idx_runs_agent_started serve it (schema.py).
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT tr.*,
                       COALESCE(c.last_response_at IS NOT NULL
                                AND (r.last_read_at IS NULL
                                     OR c.last_response_at > r.last_read_at),
                                FALSE) AS unread
                  FROM task_runs tr
             LEFT JOIN chats c ON c.id = tr.chat_id
             LEFT JOIN chat_reads r ON r.chat_id = c.id AND r.user_sub = c.user_sub
                {where} ORDER BY tr.started_at DESC NULLS LAST LIMIT %s OFFSET %s""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def _run_conditions(prefix: str, agent: str | None, status: str | None,
                    scope_user_sub: str | None, created_by: str | None,
                    exclude_task_type: str | None, agents_filter: list[str] | None,
                    edge_agents_filter: list[str] | None,
                    shared_agents: list[str] | None = None, *,
                    task_id: str | None = None, session_id: str | None = None,
                    ) -> tuple[list[str], list[Any]]:
    """The WHERE terms the run listing and its count share, so a page and
    its total always agree. A reach of exactly one agent is an equality
    (the agent index's first key); a wider reach is ``= ANY``."""
    conditions: list[str] = []
    params: list[Any] = []
    if exclude_task_type:
        conditions.append(f"{prefix}task_type IS DISTINCT FROM %s")
        params.append(exclude_task_type)
    if agent:
        conditions.append(f"{prefix}agent=%s")
        params.append(agent)
    if agents_filter is not None and agent and agent in agents_filter:
        pass  # the equality already keeps the query inside the reach
    elif agents_filter is not None and agent and edge_agents_filter and agent in edge_agents_filter:
        conditions.append(f"{prefix}scope IS DISTINCT FROM 'user'")
    elif agents_filter is not None:
        if edge_agents_filter:
            conditions.append(
                f"({prefix}agent = ANY(%s) OR ({prefix}agent = ANY(%s) "
                f"AND {prefix}scope IS DISTINCT FROM 'user'))"
            )
            params.append(list(agents_filter))
            params.append(list(edge_agents_filter))
        elif len(agents_filter) == 1:
            conditions.append(f"{prefix}agent=%s")
            params.append(agents_filter[0])
        else:
            conditions.append(f"{prefix}agent = ANY(%s)")
            params.append(list(agents_filter))
    if status:
        conditions.append(f"{prefix}status=%s")
        params.append(status)
    if scope_user_sub is not None and shared_agents is not None:
        conditions.append(
            f"(({prefix}scope='agent' AND {prefix}agent = ANY(%s))"
            f" OR ({prefix}scope='user' AND {prefix}created_by=%s))")
        params += [list(shared_agents), scope_user_sub]
    elif scope_user_sub is not None:
        conditions.append(
            f"({prefix}scope='agent' OR ({prefix}scope='user' AND {prefix}created_by=%s))")
        params.append(scope_user_sub)
    if created_by:
        conditions.append(f"{prefix}created_by=%s")
        params.append(created_by)
    if task_id:
        conditions.append(f"{prefix}task_id=%s")
        params.append(task_id)
    if session_id:
        conditions.append(f"{prefix}session_id=%s")
        params.append(session_id)
    return conditions, params


def reopen_for_person_turn(chat_id: str) -> str | None:
    """A person's turn on a task chat whose newest run has ended: that run
    reads ``running`` again for the turn, so the Task History does not
    freeze on the earlier end. Its ``completed_at`` stays, the mark that it
    already ended and reported. The run's id is the answer, and the turn's
    close ends that run (``end_run``); None when the chat has no ended run
    (a scheduler run of the chat still drives it)."""
    if not chat_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            """UPDATE task_runs SET status=%s WHERE id = (
                   SELECT id FROM task_runs WHERE chat_id=%s
                    ORDER BY COALESCE(started_at, '') DESC LIMIT 1
               ) AND status = ANY(%s) RETURNING id""",
            (run_status.RUNNING, chat_id, sorted(run_status.TERMINAL)),
        ).fetchone()
        conn.commit()
        return row["id"] if row else None


def count_active_delegate_runs(created_by: str) -> int:
    """Active (pending/running) delegated-worker runs attributed to one
    creator — the input to the per-creator spawn cap."""
    from services.scheduler import task_kinds
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM task_runs "
            "WHERE task_type=%s AND status = ANY(%s) "
            "AND created_by=%s",
            (task_kinds.RUN_DELEGATE, sorted(run_status.LIVE), created_by),
        ).fetchone()
        return row["cnt"] if row else 0


def live_delegate_run_ids_for_chat(chat_id: str) -> list[str]:
    """The live (pending/running) delegated-worker runs tied to one chat:
    those driving it (``task_runs.chat_id``) and those that will (their
    task's ``target_chat_id``: a run waiting at the lane gate has no
    ``chat_id`` yet)."""
    from services.scheduler import task_kinds
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT tr.id FROM task_runs tr "
            "LEFT JOIN dynamic_tasks dt ON dt.id = tr.task_id "
            "WHERE tr.task_type=%s AND tr.status = ANY(%s) "
            "AND (tr.chat_id=%s OR dt.target_chat_id=%s) "
            "ORDER BY tr.id",
            (task_kinds.RUN_DELEGATE, sorted(run_status.LIVE), chat_id, chat_id),
        ).fetchall()
    return [row["id"] for row in rows]


def first_delegate_round(chat_id: str) -> dict | None:
    """A lane's first delegated-worker round, the run that started the
    chat's work, whatever became of it: tied to the chat by its row
    (``task_runs.chat_id``) or by its task's ``target_chat_id`` (a round
    that has not opened yet), the earliest started, else the earliest
    delegated. Before any run exists, the delegation's own task row, which
    carries the same ``scope`` and ``created_by``. None for a chat no
    delegation drives."""
    return first_delegate_rounds([chat_id]).get(chat_id) if chat_id else None


def first_delegate_rounds(chat_ids: list[str]) -> dict[str, dict]:
    """``chat_id -> first_delegate_round`` for many chats in one go (a
    listing's rows), the chats no delegation drives left out. Each side of the
    join reads by its own index (``idx_runs_chat_started``,
    ``idx_dyn_tasks_target_chat``): every gate and build of a lane reads it."""
    from services.scheduler import task_kinds
    ids = sorted({c for c in chat_ids if c})
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            "WITH targeted AS MATERIALIZED ("
            " SELECT id, target_chat_id FROM dynamic_tasks WHERE target_chat_id = ANY(%s))"
            " SELECT DISTINCT ON (x.cid) x.cid AS lane_chat_id, tr.* FROM ("
            " SELECT chat_id AS cid, id FROM task_runs WHERE chat_id = ANY(%s)"
            " UNION ALL"
            " SELECT t.target_chat_id, r.id FROM targeted t JOIN task_runs r ON r.task_id = t.id) x"
            " JOIN task_runs tr ON tr.id = x.id LEFT JOIN dynamic_tasks dt ON dt.id = tr.task_id"
            " WHERE tr.task_type = %s"
            " ORDER BY x.cid, COALESCE(NULLIF(tr.started_at, ''), dt.created_at) NULLS LAST, tr.id",
            (ids, ids, task_kinds.RUN_DELEGATE),
        ).fetchall()
        found = {r["lane_chat_id"]: {k: v for k, v in r.items() if k != "lane_chat_id"} for r in rows}
        missing = [c for c in ids if c not in found]
        if missing:
            for r in conn.execute(
                    "SELECT DISTINCT ON (target_chat_id) target_chat_id, scope, created_by, task_type"
                    " FROM dynamic_tasks WHERE task_type=%s AND target_chat_id = ANY(%s)"
                    " ORDER BY target_chat_id, created_at",
                    (task_kinds.DELEGATE, missing)).fetchall():
                found[r["target_chat_id"]] = {"scope": r["scope"], "created_by": r["created_by"],
                                              "task_type": r["task_type"]}
    return found


def live_delegate_rounds(chat_id: str) -> list[dict]:
    """The live delegated-worker runs tied to one chat
    (``live_delegate_run_ids_for_chat``), in the order they were delegated
    (the task row's own time, then the run's id): ``{"id", "session_id",
    "status"}`` each. A run with no session on its row has not opened its
    round: it waits at the lane gate."""
    from services.scheduler import task_kinds
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT tr.id, tr.session_id, tr.status FROM task_runs tr "
            "LEFT JOIN dynamic_tasks dt ON dt.id = tr.task_id "
            "WHERE tr.task_type=%s AND tr.status = ANY(%s) "
            "AND (tr.chat_id=%s OR dt.target_chat_id=%s) "
            "ORDER BY COALESCE(dt.created_at, ''), tr.id",
            (task_kinds.RUN_DELEGATE, sorted(run_status.LIVE), chat_id, chat_id),
        ).fetchall()
    return [dict(row) for row in rows]


def live_delegations_reporting_to(chat_ids: list[str]) -> list[dict]:
    """The delegations still running that report to one of these chats:
    the delegate tasks whose callback anchor (``on_complete_chat_id``) is
    one of them and that have a live (pending/running) run, oldest first,
    one per task, as ``{"id", "description", "agent"}`` (the task's id,
    name and agent: what the caller's spawn row carries). The callers' side
    of ``live_delegate_run_ids_for_chat``. A delegate's task row goes with
    its run's end, so an ended delegation is never named."""
    from services.scheduler import task_kinds
    ids = [c for c in dict.fromkeys(chat_ids) if c]
    if not ids:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT dt.id, dt.name, dt.agent FROM dynamic_tasks dt "
            "WHERE dt.task_type=%s AND dt.on_complete_chat_id = ANY(%s) "
            "AND EXISTS (SELECT 1 FROM task_runs tr WHERE tr.task_id = dt.id "
            "AND tr.status = ANY(%s)) "
            "ORDER BY dt.created_at, dt.id",
            (task_kinds.DELEGATE, ids, sorted(run_status.LIVE)),
        ).fetchall()
    return [{"id": row["id"], "description": row["name"], "agent": row["agent"]} for row in rows]


def count_runs_by_task(task_ids: list[str]) -> dict[str, int]:
    """Runs recorded in ``task_runs`` per task id — what a task view shows as
    its run count. The ``dynamic_tasks.run_count`` column is a continuation's
    bound (``increment_dynamic_task_run_count``) and stays 0 for every
    scheduled task, so it must never be read as "how many times it ran"."""
    ids = [t for t in dict.fromkeys(task_ids) if t]
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT task_id, COUNT(*) AS cnt FROM task_runs "
            "WHERE task_id = ANY(%s) GROUP BY task_id",
            (ids,),
        ).fetchall()
    return {row["task_id"]: int(row["cnt"]) for row in rows}


def get_run_count(agent: str | None = None, status: str | None = None,
                  scope_user_sub: str | None = None,
                  created_by: str | None = None,
                  exclude_task_type: str | None = None,
                  agents_filter: list[str] | None = None,
                  edge_agents_filter: list[str] | None = None,
                  shared_agents: list[str] | None = None, *,
                  task_id: str | None = None, session_id: str | None = None) -> int:
    """How many runs ``list_runs`` pages through with the same filters."""
    conditions, params = _run_conditions(
        "", agent, status, scope_user_sub, created_by, exclude_task_type,
        agents_filter, edge_agents_filter, shared_agents, task_id=task_id, session_id=session_id,
    )
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with get_conn() as conn:
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM task_runs {where}", params).fetchone()
        return row["cnt"] if row else 0


# ---------------------------------------------------------------------------
# Run statistics
# ---------------------------------------------------------------------------


def get_stats() -> dict:
    # A day is a range on the ISO text (idx_runs_started_at serves it); a
    # LIKE on the prefix could not use the index.
    today = datetime.now(timezone.utc).date()
    day, next_day = today.isoformat(), (today + timedelta(days=1)).isoformat()
    with get_conn() as conn:
        total_today = conn.execute(
            "SELECT COUNT(*) AS cnt FROM task_runs WHERE started_at >= %s AND started_at < %s",
            (day, next_day),
        ).fetchone()["cnt"]
        running = conn.execute(
            "SELECT COUNT(*) AS cnt FROM task_runs WHERE status=%s", (run_status.RUNNING,),
        ).fetchone()["cnt"]
        failed_today = conn.execute(
            "SELECT COUNT(*) AS cnt FROM task_runs "
            "WHERE status=%s AND started_at >= %s AND started_at < %s",
            (run_status.FAILED, day, next_day),
        ).fetchone()["cnt"]
        return {"total_today": total_today, "running": running, "failed_today": failed_today}


# --- Dynamic tasks ---


def create_dynamic_task(task_id: str, agent: str, name: str, prompt: str, llm_mode: str,
                        task_type: str, schedule: str | None, run_at: str | None,
                        delay_seconds: int | None, timeout_seconds: int,
                        created_by: str | None,
                        on_complete_agent: str | None = None,
                        on_complete_prompt: str | None = None,
                        on_complete_session_id: str | None = None,
                        on_complete_chat_id: str | None = None,
                        continue_session: str | None = None,
                        use_persistent: bool = False,
                        scope: str = "user",
                        notification_mode: str = "manual",
                        notify_severity: str = "info",
                        user_tz: str | None = None,
                        interval_seconds: int | None = None,
                        community_template: str | None = None,
                        community_template_item_slug: str | None = None,
                        target_chat_id: str | None = None,
                        max_runs: int | None = None,
                        until_at: str | None = None,
                        override_model: str | None = None,
                        override_execution_path: str | None = None,
                        permission_mode: str = "",
                        app_id: str | None = None,
                        app_handler: str | None = None,
                        checks: str = "",
                        target_machine: str = "",
                        notify_audience: str = roles.EDITOR,
                        spender_sub: str | None = None,
                        role_cap: str = "",
                        attended_by_turn: bool = False) -> None:
    """Insert a dynamic_tasks row.

    ``app_id`` + ``app_handler`` mark an app handler's schedule row
    (``task_type='app'``): the runner writes a delivery
    for it instead of opening a session.

    ``community_template`` + ``community_template_item_slug`` are populated
    when the row is seeded by the community-agents installer. The
    unique partial index on ``(agent, item_slug[, created_by])`` makes the
    seed call idempotent — re-running the installer is safe.

    ``target_chat_id`` runs the task's turn inside that existing chat
    (chat-surface delegation + continuations); ``max_runs``/``until_at``
    bound recurring continuations.

    ``override_model`` / ``override_execution_path`` pin this task's runs to
    a specific model / execution layer. Empty (the default) = inherit the
    agent's default at fire time; the caller validates against the agent's
    envelope before writing. ``permission_mode`` is the run's mode: '' for
    Don't Ask, ``autoReview`` for Auto.

    ``target_machine`` is the machine the task's runs use: "" for the
    agent's default, ``local`` for the server, else a machine id; the
    caller validates it for the task's run person before writing.

    ``notify_audience`` is who is told: the lowest per-agent role an
    agent-scope task's notifications reach (``editor`` for a new task).

    ``spender_sub`` is the person whose accounts a lane or a judge spends,
    as the platform recorded it (``core/config/spender.py``); None for any
    other row. ``role_cap`` is the role the task keeps
    (``auth/providers.work_cap``), "" for none. ``attended_by_turn``: a
    person's own turn delegated the task's chat lane (the spawn route's
    answer, ``task_config_builder.attended_chat_worker`` reads it).
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO dynamic_tasks
               (id, agent, name, prompt, llm_mode, task_type, schedule, run_at,
                delay_seconds, interval_seconds, timeout_seconds, created_at, created_by,
                on_complete_agent, on_complete_prompt, on_complete_session_id,
                on_complete_chat_id, continue_session, use_persistent, scope,
                notification_mode, notify_severity, user_tz,
                community_template, community_template_item_slug,
                target_chat_id, max_runs, until_at,
                override_model, override_execution_path, permission_mode, app_id, app_handler,
                checks, target_machine, notify_audience, spender_sub, role_cap, attended_by_turn)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (task_id, agent, name, prompt, llm_mode, task_type, schedule, run_at,
             delay_seconds, interval_seconds, timeout_seconds, now, created_by,
             on_complete_agent, on_complete_prompt, on_complete_session_id,
             on_complete_chat_id, continue_session, use_persistent, scope,
             notification_mode, notify_severity, user_tz,
             community_template, community_template_item_slug,
             target_chat_id, max_runs, until_at,
             override_model or "", override_execution_path or "", permission_mode or "",
             app_id, app_handler, checks or "", target_machine or "", notify_audience or roles.EDITOR,
             spender_sub, role_cap or "", bool(attended_by_turn)),
        )
        conn.commit()


#: Ranks of the roles a stored ``role_cap`` may hold, each ``roles.rank``'s
#: (``external`` -1, a word outside the table 0, with viewer) and none ('')
#: above every role: the lower of two is kept in one statement.
_CAP_RANK_SQL = ("CASE {col} WHEN '' THEN " + str(len(roles.EFFECTIVE_ROLES)) + " "
                 + " ".join(f"WHEN '{role}' THEN {roles.rank(role)}"
                            for role in (*roles.EFFECTIVE_ROLES, roles.EXTERNAL))
                 + " ELSE 0 END")


def lower_task_role_cap(task_id: str, cap: str) -> None:
    """Keep the lower of the task's stored ``role_cap`` and ``cap`` ("" is
    none, ranked above every role), in one statement, so an edit that stores
    none never raises a capped one."""
    _lower_role_cap("dynamic_tasks", task_id, cap)


def lower_meeting_role_cap(meeting_id: str, cap: str) -> None:
    """``lower_task_role_cap`` for a meeting that has not started yet: its
    one run is its start."""
    _lower_role_cap("meetings", meeting_id, cap, "status = 'pending'")


def _lower_role_cap(table: str, row_id: str, cap: str, also: str = "TRUE") -> None:
    if not cap:
        return
    have, new = _CAP_RANK_SQL.format(col="role_cap"), _CAP_RANK_SQL.format(col="%s")
    with get_conn() as conn:
        conn.execute(
            f"UPDATE {table} SET role_cap = %s WHERE id = %s AND {new} < {have} AND {also}",
            (cap, row_id, cap),
        )
        conn.commit()


def find_template_task(agent: str, item_slug: str, created_by: str | None = None) -> dict | None:
    """The task a template or bundle item seeded (the idempotency key)."""
    with get_conn() as conn:
        if created_by:
            row = conn.execute(
                "SELECT * FROM dynamic_tasks WHERE agent=%s AND community_template_item_slug=%s "
                "AND created_by=%s", (agent, item_slug, created_by)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM dynamic_tasks WHERE agent=%s AND community_template_item_slug=%s "
                "AND scope='agent'", (agent, item_slug)).fetchone()
        return dict(row) if row else None


def list_app_handler_tasks(app_id: str) -> list[dict]:
    """The schedule rows of one app's handlers."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM dynamic_tasks WHERE app_id=%s ORDER BY app_handler", (app_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_dynamic_task(task_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM dynamic_tasks WHERE id=%s", (task_id,)).fetchone()
        return dict(row) if row else None


def get_dynamic_task_names(task_ids: list[str]) -> dict[str, str]:
    """``task_id → name`` for the definitions that exist AND carry a name,
    one query; ``{}`` for an empty list with no query. A row with no name is
    absent, so ``names.get(task_id)`` reads exactly as ``dyn.get("name")``
    did per row."""
    ids = list(dict.fromkeys(t for t in task_ids if t))
    if not ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, name FROM dynamic_tasks WHERE id = ANY(%s)", (ids,),
        ).fetchall()
        return {r["id"]: r["name"] for r in rows if r["name"]}


def list_dynamic_tasks(agent: str | None = None, enabled_only: bool = False) -> list[dict]:
    conditions = []
    params: list[Any] = []
    if agent:
        conditions.append("agent=%s")
        params.append(agent)
    if enabled_only:
        conditions.append("enabled=TRUE")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM dynamic_tasks {where} ORDER BY created_at DESC", params
        ).fetchall()
        return [dict(r) for r in rows]


def count_dynamic_tasks_by_agent() -> dict[str, int]:
    """Return {agent_slug: task_count} for all agents with at least one task.

    GLOBAL count (every scope + every user). Only for admin/API-key callers; the
    user-facing agents grid uses :func:`count_user_visible_dynamic_tasks_by_agent`
    so the per-agent number matches what that user sees on the Scheduled Tasks tab.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent, COUNT(*) AS cnt FROM dynamic_tasks GROUP BY agent"
        ).fetchall()
        return {r["agent"]: r["cnt"] for r in rows}


def audience_of_session(session_id: str) -> str | None:
    """Who is told for an agent-scope notification a session sends: the
    ``notify_audience`` of the task behind its running run (the narrowest of
    several); with no running run (a continuation's wake, a worker's report
    delivered after the run ended), the latest run of the session's chat, of
    any status. ``editor`` for a run whose task row is gone; None for a
    session whose chat carries no run (a person's chat, a meeting)."""
    if not session_id:
        return None
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT dt.notify_audience FROM task_runs tr "
            "LEFT JOIN dynamic_tasks dt ON dt.id = tr.task_id "
            "WHERE tr.session_id = %s AND tr.status = ANY(%s)",
            (session_id, sorted(run_status.LIVE)),
        ).fetchall()
        if not rows:
            rows = conn.execute(
                "SELECT dt.notify_audience FROM task_runs tr "
                "LEFT JOIN dynamic_tasks dt ON dt.id = tr.task_id "
                "WHERE tr.chat_id = (SELECT id FROM chats WHERE session_id = %s "
                "ORDER BY updated_at DESC LIMIT 1) "
                "ORDER BY COALESCE(tr.started_at, '') DESC LIMIT 1",
                (session_id,),
            ).fetchall()
    if not rows:
        return None
    return max((r["notify_audience"] or roles.EDITOR for r in rows), key=roles.rank)


def chat_ids_with_agent_runs(chat_ids: list[str]) -> set[str]:
    """The chats among ``chat_ids`` that carry an agent-scope run (a task
    run's chat, a delegated worker's): one indexed read."""
    ids = [c for c in dict.fromkeys(chat_ids) if c]
    if not ids:
        return set()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT chat_id FROM task_runs WHERE chat_id = ANY(%s) "
            "AND scope IS DISTINCT FROM 'user'", (ids,),
        ).fetchall()
    return {r["chat_id"] for r in rows}


def count_user_visible_dynamic_tasks_by_agent(user_sub: str,
                                              shared_agents: list[str] | None = None) -> dict[str, int]:
    """Return {agent_slug: task_count} of tasks ``user_sub`` may see: agent-scoped
    (shared; on ``shared_agents`` when given, the agents whose own work the
    viewer sees) + their OWN user-scoped. Never counts other users' user-scoped
    tasks. Mirrors the Scheduled Tasks tab's filter (api/tasks/tasks.py::list_tasks)."""
    shared = "scope='agent'" if shared_agents is None else "(scope='agent' AND agent = ANY(%s))"
    params: tuple = (user_sub,) if shared_agents is None else (list(shared_agents), user_sub)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent, COUNT(*) AS cnt FROM dynamic_tasks "
            f"WHERE {shared} OR (scope='user' AND created_by=%s) "
            "GROUP BY agent",
            params,
        ).fetchall()
        return {r["agent"]: r["cnt"] for r in rows}


def count_recent_runs_by_agent(since: str, user_sub: str,
                               shared_agents: list[str] | None = None) -> dict[str, int]:
    """{agent: run_count} for task runs started since ``since`` that this
    user may see — agent-scoped (shared, on ``shared_agents`` when given: the
    agents whose own work the viewer sees) + their OWN user-scoped, the same
    predicate as :func:`count_user_visible_dynamic_tasks_by_agent`. Feeds the
    agents-map heat (task half); ``idx_runs_started_at`` keeps it cheap."""
    shared = "scope='agent'" if shared_agents is None else "(scope='agent' AND agent = ANY(%s))"
    params: tuple = ((since, user_sub) if shared_agents is None
                     else (since, list(shared_agents), user_sub))
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent, COUNT(*) AS cnt FROM task_runs "
            "WHERE started_at >= %s "
            f"AND ({shared} OR (scope='user' AND created_by=%s)) "
            "GROUP BY agent",
            params,
        ).fetchall()
        return {r["agent"]: r["cnt"] for r in rows}


def count_active_clocked_tasks(*, created_by: str | None = None, scope: str | None = None,
                               agent: str | None = None) -> int:
    """The rows that count toward the task caps (``api/tasks/task_quota.py``,
    whose ``counted_task`` is this predicate's Python twin): enabled,
    scheduled or one-time and not yet fired, not an app handler's row, not
    seeded by a template."""
    from services.scheduler import task_kinds
    conditions = ["enabled = TRUE", "task_type = ANY(%s)", "NOT fired",
                  "app_id IS NULL", "community_template IS NULL"]
    params: list[Any] = [[task_kinds.SCHEDULED, task_kinds.ONE_TIME]]
    if created_by is not None:
        conditions.append("created_by = %s")
        params.append(created_by)
    if scope is not None:
        conditions.append("scope = %s")
        params.append(scope)
    if agent is not None:
        conditions.append("agent = %s")
        params.append(agent)
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM dynamic_tasks WHERE {' AND '.join(conditions)}",
            params,
        ).fetchone()
        return int(row["cnt"]) if row else 0


def count_active_continuations(*, target_chat_id: str | None = None,
                               agent: str | None = None) -> int:
    """The pending self-continuations of one chat or one agent."""
    from services.scheduler import task_kinds
    conditions = ["enabled = TRUE", "task_type = %s"]
    params: list[Any] = [task_kinds.CONTINUATION]
    if target_chat_id is not None:
        conditions.append("target_chat_id = %s")
        params.append(target_chat_id)
    if agent is not None:
        conditions.append("agent = %s")
        params.append(agent)
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM dynamic_tasks WHERE {' AND '.join(conditions)}",
            params,
        ).fetchone()
        return int(row["cnt"]) if row else 0


def _transferable(kinds: list[str]) -> tuple[str, list[Any]]:
    """The predicate over agent-scope ``dynamic_tasks`` rows, with its
    parameters, of the tasks of ``kinds`` a transfer visits. A
    self-continuation is visited only when its chat runs as the agent itself
    (a Shared-only agent's shared chat or an agent-scope task chat, which
    take the editor tier to drive) or is gone: one on a phone call's chat
    is its caller's wake at their own role, whatever that role is, and
    stays theirs."""
    from core.session import session_kind
    from services.scheduler import task_kinds
    others = [k for k in kinds if k != task_kinds.CONTINUATION]
    if task_kinds.CONTINUATION not in kinds:
        return "task_type = ANY(%s) AND app_id IS NULL", [others]
    return ("app_id IS NULL AND (task_type = ANY(%s) OR (task_type = %s AND NOT EXISTS ("
            "SELECT 1 FROM chats c WHERE c.id = dynamic_tasks.target_chat_id "
            "AND NOT starts_with(c.user_sub, %s) AND NOT starts_with(c.user_sub, %s))))",
            [others, task_kinds.CONTINUATION, session_kind.SHARED_CHAT_OWNER_PREFIX,
             session_kind.TASK_CHAT_OWNER_PREFIX])


def agents_with_automations_by(sub: str, kinds: list[str]) -> list[str]:
    """Every agent holding an agent-scope task of ``kinds`` (see
    ``_transferable``), trigger or scheduled notification the person
    created, or an agent-scope trigger whose inline notification names them
    (the offboarding transfer's work list)."""
    tasks_where, tasks_params = _transferable(kinds)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT agent FROM dynamic_tasks
               WHERE scope='agent' AND created_by=%s AND {tasks_where}
               UNION SELECT agent FROM triggers
               WHERE scope='agent' AND created_by=%s AND app_id IS NULL
               UNION SELECT agent FROM triggers
               WHERE scope='agent' AND notify_target_scope='user' AND notify_target=%s
               UNION SELECT agent_slug FROM notifications
               WHERE scope='agent' AND created_by=%s AND agent_slug IS NOT NULL
               ORDER BY 1""",
            (sub, *tasks_params, sub, sub, sub),
        ).fetchall()
        return [r["agent"] for r in rows]


def agents_with_user_scope_automations(sub: str) -> list[str]:
    """Every agent holding a user-scope task or trigger the person created
    or a user-scope notification aimed at them."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT agent FROM dynamic_tasks WHERE scope='user' AND created_by=%s
               UNION SELECT agent FROM triggers WHERE scope='user' AND created_by=%s
               UNION SELECT agent_slug FROM notifications
               WHERE scope='user' AND target=%s AND agent_slug IS NOT NULL
               ORDER BY 1""",
            (sub, sub, sub),
        ).fetchall()
        return [r["agent"] for r in rows]


def list_automation_creators(kinds: list[str]) -> list[tuple[str, str]]:
    """Every distinct ``(agent, created_by)`` over the agent-scope rows a
    transfer can move (the boot reconcile's work list; the tasks as
    ``_transferable`` selects them)."""
    tasks_where, tasks_params = _transferable(kinds)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT agent, created_by FROM dynamic_tasks
               WHERE scope='agent' AND created_by <> '' AND {tasks_where}
               UNION SELECT agent, created_by FROM triggers
               WHERE scope='agent' AND created_by <> '' AND app_id IS NULL
               UNION SELECT agent_slug, created_by FROM notifications
               WHERE scope='agent' AND created_by <> '' AND agent_slug IS NOT NULL
               ORDER BY 1, 2""",
            tasks_params,
        ).fetchall()
        return [(r["agent"], r["created_by"]) for r in rows]


def transfer_agent_scope_automations(agent: str, from_sub: str, to_sub: str, kinds: list[str],
                                     *, from_names: tuple[str, ...] = ()) -> dict | None:
    """Move the person's agent-scope automations on ``agent`` to ``to_sub``
    in one transaction: their tasks of ``kinds`` (an app handler's row stays
    with its app), their triggers, their scheduled notifications, and the
    inline notification target of any agent-scope trigger on the agent that
    names them. Each moved row keeps its first creator in
    ``transferred_from`` across hops and stamps the hop in
    ``transferred_at``. Their self-continuations on a chat that runs as the
    agent (when ``kinds`` names the kind; ``_transferable``) are deleted
    instead: a chat's own bounded wake is not a standing automation, and it
    never changes hands. They are returned under ``continuations``. A
    continuation on a phone call's chat is the caller's own and stays.

    The person's ``users`` row is locked FOR SHARE for the transaction (the
    membership writers take it FOR UPDATE), and their standing is read
    under that lock: a person who holds the editor tier there again was
    re-added since the event, and None is returned with nothing moved. A
    deleted person has no row, locks nothing and always moves.
    """
    from auth import roles
    from services.scheduler import task_kinds
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        person = conn.execute(
            "SELECT role FROM users WHERE sub=%s FOR SHARE", (from_sub,)).fetchone()
        if person:
            agent_roles = {r["agent"]: r["agent_role"] for r in conn.execute(
                "SELECT agent, COALESCE(agent_role, 'viewer') AS agent_role "
                "FROM user_agents WHERE sub=%s", (from_sub,)).fetchall()}
            if roles.can_edit(roles.effective_role(person["role"], agent_roles, agent)):
                conn.rollback()
                return None
        ended = []
        if task_kinds.CONTINUATION in kinds:
            ended_where, ended_params = _transferable([task_kinds.CONTINUATION])
            ended = conn.execute(
                f"""DELETE FROM dynamic_tasks
                   WHERE agent=%s AND scope='agent' AND created_by=%s AND {ended_where}
                   RETURNING id, name, task_type""",
                (agent, from_sub, *ended_params),
            ).fetchall()
        tasks = conn.execute(
            """UPDATE dynamic_tasks
               SET created_by=%s, transferred_from=COALESCE(NULLIF(transferred_from, ''), created_by),
                   transferred_at=%s
               WHERE agent=%s AND scope='agent' AND created_by=%s AND task_type = ANY(%s)
                 AND app_id IS NULL
               RETURNING id, name, task_type""",
            (to_sub, now, agent, from_sub, [k for k in kinds if k != task_kinds.CONTINUATION]),
        ).fetchall()
        from storage.automation import notification_store, trigger_store
        triggers, retargeted = trigger_store.transfer_agent_scope(
            conn, agent, from_sub, to_sub, now, from_names=from_names)
        notifications = notification_store.transfer_agent_scope(conn, agent, from_sub, to_sub, now)
        conn.commit()
    return {
        "tasks": [dict(r) for r in tasks],
        "continuations": [dict(r) for r in ended],
        "triggers": triggers,
        "notifications": notifications,
        "retargeted": retargeted,
        "transferred_at": now,
    }


def delete_dynamic_task(task_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM dynamic_tasks WHERE id=%s", (task_id,))
        conn.commit()
        return cur.rowcount > 0


def list_running_task_runs() -> list[dict]:
    """Currently-running task runs joined with their task's name — the
    sibling-awareness "background tasks" feed."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT r.id AS run_id, r.task_id, r.agent, r.task_type, r.scope, "
            "       r.created_by, r.chat_id, COALESCE(d.name, '') AS name "
            "FROM task_runs r LEFT JOIN dynamic_tasks d ON d.id = r.task_id "
            "WHERE r.status=%s", (run_status.RUNNING,),
        ).fetchall()
        return [dict(r) for r in rows]


def list_continuations_for_chat(chat_id: str) -> list[dict]:
    """Pending continuation rows targeting this chat — cancelled alongside a
    chat delete (a deleted chat must never be woken)."""
    if not chat_id:
        return []
    from services.scheduler import task_kinds
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM dynamic_tasks "
            "WHERE task_type=%s AND target_chat_id=%s",
            (task_kinds.CONTINUATION, chat_id),
        ).fetchall()
        return [dict(r) for r in rows]


def set_dynamic_task_fired(task_id: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET fired=TRUE WHERE id=%s", (task_id,))
        conn.commit()


def increment_dynamic_task_run_count(task_id: str) -> int:
    """Bump run_count and return the new value (0 if the row is gone).

    Used by recurring continuations to enforce their max_runs bound —
    atomic so concurrent fires can't double-count."""
    with get_conn() as conn:
        row = conn.execute(
            "UPDATE dynamic_tasks SET run_count = run_count + 1 "
            "WHERE id=%s RETURNING run_count",
            (task_id,),
        ).fetchone()
        conn.commit()
        return row["run_count"] if row else 0


def update_dynamic_task_on_complete(
    task_id: str,
    on_complete_agent: str | None,
    on_complete_prompt: str | None,
    on_complete_session_id: str | None,
    on_complete_chat_id: str | None = None,
) -> None:
    """Set or clear the on_complete callback fields for a running task.

    Called by create_task_and_wait when the SSE wait times out — registers
    a late callback so the agent is still notified when the task finishes.
    """
    with get_conn() as conn:
        conn.execute(
            """UPDATE dynamic_tasks
               SET on_complete_agent=%s, on_complete_prompt=%s, on_complete_session_id=%s,
                   on_complete_chat_id=%s
               WHERE id=%s""",
            (on_complete_agent, on_complete_prompt, on_complete_session_id,
             on_complete_chat_id, task_id),
        )
        conn.commit()


def set_dynamic_task_enabled(task_id: str, enabled: bool) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET enabled=%s WHERE id=%s", (enabled, task_id))
        conn.commit()


# Columns the edit_task API and MCP tool may touch. Anything outside this
# whitelist (id, agent, scope, source-internal fields, callback fields) is
# rejected at the helper level; the last three below are set by the route
# alone, never from a request body.
_EDITABLE_TASK_COLUMNS = {
    "name",
    "prompt",
    "schedule",
    "run_at",
    "interval_seconds",  # recurring every N seconds — mutually exclusive with schedule/run_at
    "timeout_seconds",
    "notification_mode",
    "notify_severity",
    "task_type",  # auto-derived by the service helper when timing fields change
    "user_tz",  # IANA timezone snapshot — change forces re-register with new trigger TZ
    "checks",  # the refs attached to the task's runs (a JSON list, '' = none)
    "notify_audience",  # who is told: the lowest per-agent role its notifications reach
    # Per-task execution overrides — retune a live schedule onto another
    # model / engine, or pass "" to fall back to the agent's default. Both
    # are re-validated against the agent's envelope by the API layer.
    "override_model",
    "override_execution_path",
    # The machine the task's runs use ("" = the agent's default), validated
    # for the task's run person by the API layer.
    "target_machine",
    # The run's permission mode ('' = Don't Ask, autoReview = Auto).
    "permission_mode",
    # An adopting prompt edit (the offboarding transfer) clears the record
    # and makes the row the adopter's.
    "transferred_from",
    "created_by",
    # Cleared when an edit gives a seeded row a clock (the row then counts
    # toward the task caps).
    "community_template",
}


def update_dynamic_task(task_id: str, fields: dict) -> bool:
    """Apply a partial update to a dynamic_tasks row.

    Only columns in ``_EDITABLE_TASK_COLUMNS`` are accepted. Unknown columns
    are silently dropped (the API layer validates the request schema before
    we get here, so unknown columns shouldn't reach this function in normal
    flow). Pass ``None`` for a field to set it to NULL (used to clear the
    opposing timing field on mode switch — e.g., setting ``run_at=None``
    when switching from one-time to recurring).

    Returns True if the row exists and was updated.
    """
    safe = {k: v for k, v in fields.items() if k in _EDITABLE_TASK_COLUMNS}
    if not safe:
        return False
    set_clause = ", ".join(f"{k}=%s" for k in safe.keys())
    params = list(safe.values()) + [task_id]
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE dynamic_tasks SET {set_clause} WHERE id=%s",
            params,
        )
        conn.commit()
        return cur.rowcount > 0


def drop_continue_session(task_id: str) -> None:
    """The task continues no session from here: the one it named failed the
    rule when it fired (``runner._continues_none``)."""
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET continue_session = NULL WHERE id = %s", (task_id,))
        conn.commit()


def get_task_session(task_id: str) -> str | None:
    """The session of a task's newest ended run that has one: a lane a person
    stopped is continued as one that finished."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT session_id FROM task_runs WHERE task_id=%s AND status = ANY(%s) "
            "AND COALESCE(session_id, '') <> '' ORDER BY started_at DESC LIMIT 1",
            (task_id, sorted(run_status.TERMINAL)),
        ).fetchone()
        return row["session_id"] if row else None


# --- Session → run lookup ---


def chats_of_session(session_id: str) -> list[dict]:
    """Every chat row whose session is ``session_id``, newest first: what a
    task that continues the session reaches."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chats WHERE session_id = %s ORDER BY updated_at DESC",
            (session_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def round_chats_of_session(session_id: str) -> list[str]:
    """The chats of the runs on ``session_id``, each once, in the order
    their first run started: a worker's rounds, which an engine that keeps
    no history of its own rebuilds its conversation from."""
    if not session_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT chat_id FROM task_runs WHERE session_id=%s AND COALESCE(chat_id, '') <> '' "
            "GROUP BY chat_id ORDER BY MIN(started_at) ASC NULLS LAST",
            (session_id,),
        ).fetchall()
        return [r["chat_id"] for r in rows]


def get_run_by_session(session_id: str) -> dict | None:
    """Return the most recent ``task_runs`` row for ``session_id``, or None.

    Pulls the latest run for the sid so this works for both in-flight
    (``running``/``pending``) and just-completed runs.
    """
    if not session_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM task_runs WHERE session_id=%s "
            "ORDER BY started_at DESC NULLS LAST LIMIT 1",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

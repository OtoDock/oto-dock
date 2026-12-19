"""Usage-record and usage-limit queries.

Part of the ``storage.database`` facade; import names from
``storage.database`` rather than this module directly. All functions are
synchronous (called via ``asyncio.to_thread`` from async code).
"""

import json
from datetime import datetime, timezone
from typing import Any

from storage.pg import get_conn

# ---------------------------------------------------------------------------
# Usage records
# ---------------------------------------------------------------------------

def insert_usage_record(
    user_sub: str | None, agent: str, scope: str, source_type: str,
    source_id: str | None, cost_usd: float, input_tokens: int = 0,
    output_tokens: int = 0, cache_read: int = 0, cache_write: int = 0,
    message_count: int = 0, provider: str = "anthropic",
    source_key: str = "default", model: str = "",
    audio_seconds: float | None = None, billing_unit: str | None = None,
) -> int:
    """Insert one usage row. ``audio_seconds`` / ``billing_unit`` are set by the
    chat-audio (TTS/STT) + transcribe endpoints — those are NOT MCP tool calls,
    so the cost engine never fires for them; they bill via this direct path
    (which, unlike usage_service, also records $0/free-tier seconds). Set
    ``provider`` explicitly for audio rows (don't default it to anthropic)."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO usage_records
               (user_sub, agent, scope, source_type, source_id, cost_usd,
                input_tokens, output_tokens, cache_read, cache_write,
                message_count, provider, source_key, model,
                audio_seconds, billing_unit, created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (user_sub, agent, scope, source_type, source_id, cost_usd,
             input_tokens, output_tokens, cache_read, cache_write,
             message_count, provider, source_key, model,
             audio_seconds, billing_unit, now),
        )
        row_id = cur.fetchone()["id"]
        conn.commit()
        return row_id


def insert_usage_records_batch(rows: list[dict]) -> list[int]:
    """Insert N usage rows in one transaction. Returns row IDs in input order.

    Each row is a dict matching insert_usage_record's kwargs (minus the
    timestamp, which is generated here). Used by the pump so the LLM row
    and per-MCP rows for one turn either all land or all roll back.
    """
    if not rows:
        return []
    with get_conn() as conn:
        ids = _insert_usage_rows(conn, rows)
        conn.commit()
    return ids


def _insert_usage_rows(conn, rows: list[dict]) -> list[int]:
    now = datetime.now(timezone.utc).isoformat()
    ids: list[int] = []
    for r in rows:
        cur = conn.execute(
            """INSERT INTO usage_records
               (user_sub, agent, scope, source_type, source_id, cost_usd,
                input_tokens, output_tokens, cache_read, cache_write,
                message_count, provider, source_key, model, created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (r.get("user_sub"), r.get("agent", ""), r.get("scope", "user"),
             r.get("source_type", "chat"), r.get("source_id"),
             r.get("cost_usd", 0), r.get("input_tokens", 0),
             r.get("output_tokens", 0), r.get("cache_read", 0),
             r.get("cache_write", 0), r.get("message_count", 0),
             r.get("provider", "anthropic"), r.get("source_key", "default"),
             r.get("model", ""), now),
        )
        ids.append(cur.fetchone()["id"])
    return ids


def book_fee_once(chat_id: str, usage_row: dict, amount: float, event_type: str,
                  event: dict) -> bool:
    """A paid call's fee, booked between two turns in ONE transaction: the
    usage row, the chat's total and the fee's own row. ``event["call_key"]``
    (the session, the thread and the call's id) is the guard: a chat that
    already has a fee row of that key books nothing, so a call is counted
    once whoever reads it again. An empty key is never matched. False when
    nothing was booked."""
    from storage.chat.db_chats import add_chat_message_on
    key = str(event.get("call_key") or "")
    with get_conn() as conn:
        if key and conn.execute(
                """SELECT 1 FROM chat_messages
                    WHERE chat_id = %s AND event_type = %s
                      AND CASE WHEN event_type = %s THEN event_data::jsonb->>'call_key' END = %s
                    LIMIT 1""",
                (chat_id, event_type, event_type, key)).fetchone():
            return False
        if not conn.execute("SELECT 1 FROM chats WHERE id = %s", (chat_id,)).fetchone():
            return False
        _insert_usage_rows(conn, [usage_row])
        conn.execute(
            "UPDATE chats SET total_cost = COALESCE(total_cost, 0) + %s, updated_at = %s WHERE id = %s",
            (amount, datetime.now(timezone.utc).isoformat(), chat_id))
        add_chat_message_on(conn, chat_id, "event", "", event_type, json.dumps(event))
        conn.commit()
    return True


def get_usage_totals_by_provider(start: str, end: str) -> list[dict]:
    """Platform-wide cost + message rollup grouped by provider only.

    Combines user-scope and agent-scope rows. Used for the top-level
    "Costs by Provider" admin view. Returns rows ordered by cost desc.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT provider,"
            " COALESCE(SUM(cost_usd),0) as cost,"
            " COALESCE(SUM(message_count),0) as message_count"
            " FROM usage_records"
            " WHERE created_at>=%s AND created_at<%s"
            " GROUP BY provider"
            " ORDER BY cost DESC",
            (start, end),
        ).fetchall()
        return [dict(r) for r in rows]


def get_usage_totals_by_model(start: str, end: str) -> list[dict]:
    """Platform-wide cost + message rollup grouped by (provider, model).

    Combines user-scope and agent-scope rows. Used for the top-level
    "Costs by Model" admin view. Returns rows ordered by cost desc.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT provider, model,"
            " COALESCE(SUM(cost_usd),0) as cost,"
            " COALESCE(SUM(message_count),0) as message_count"
            " FROM usage_records"
            " WHERE created_at>=%s AND created_at<%s"
            " GROUP BY provider, model"
            " ORDER BY cost DESC",
            (start, end),
        ).fetchall()
        return [dict(r) for r in rows]


def get_usage_provider_breakdown(scope: str, start: str, end: str) -> list[dict]:
    """Per-(target, provider, model) cost rollup for admin breakdown.

    Group key depends on scope so the user view doesn't over-split:
      - scope='user'  → GROUP BY user_sub, provider, model (one row per
        provider/model per user, summed across all the user's agents)
      - scope='agent' → GROUP BY agent, provider, model (one row per
        provider/model per agent)

    Returns rows ordered by cost desc, each with `user_sub`, `agent`,
    `provider`, `model`, `cost`. The unused key is NULL.
    """
    if scope == "user":
        sql = (
            "SELECT user_sub, NULL::text as agent, provider, model,"
            " COALESCE(SUM(cost_usd),0) as cost"
            " FROM usage_records"
            " WHERE scope='user' AND created_at>=%s AND created_at<%s"
            " GROUP BY user_sub, provider, model"
            " ORDER BY cost DESC"
        )
    elif scope == "agent":
        sql = (
            "SELECT NULL::text as user_sub, agent, provider, model,"
            " COALESCE(SUM(cost_usd),0) as cost"
            " FROM usage_records"
            " WHERE scope='agent' AND created_at>=%s AND created_at<%s"
            " GROUP BY agent, provider, model"
            " ORDER BY cost DESC"
        )
    else:
        raise ValueError(f"scope must be 'user' or 'agent', got {scope!r}")
    with get_conn() as conn:
        rows = conn.execute(sql, (start, end)).fetchall()
        return [dict(r) for r in rows]


# Classify a user-scoped usage row by who paid, via the serving subscription
# (usage_records.source_key -> execution_layer_subscriptions.id, both TEXT). Used
# by `basis=` below and the admin per-user split. Null-safe (IS DISTINCT FROM):
#   - platform: a borrowed platform credential (api_key/relay/local_endpoint owned
#     by someone other than the user; hosted relay owner_sub='' counts).
#   - self:     the user's OWN subscription (any auth_type incl. oauth/own api_key).
# A tool's fee names who paid the tool's vendor instead (``pump_rows.fee_owner``):
# TOOL_LENT, a key that is not the person's own, counts as platform-paid;
# TOOL_OWN, their own account, in neither. Rows whose source_key matches no
# subscription (a fee from before that, a title, legacy 'default') are
# "unattributed" — counted by NEITHER predicate.
TOOL_LENT = "tool:lent"
TOOL_OWN = "tool:own"
_PLATFORM_PAID_PRED = (
    "((els.id IS NOT NULL AND els.owner_sub IS DISTINCT FROM ur.user_sub"
    " AND els.auth_type IN ('api_key','relay','local_endpoint'))"
    f" OR ur.source_key = '{TOOL_LENT}')"
)
_SELF_PAID_PRED = "els.id IS NOT NULL AND els.owner_sub IS NOT DISTINCT FROM ur.user_sub"
# The self-paid subset that is real money: the user's own API key (an own
# OAuth account is a flat fee). What the user's own dollar cap gates.
_SELF_API_KEY_PRED = _SELF_PAID_PRED + " AND els.auth_type = 'api_key'"
_BASIS_PREDS = {
    "platform": _PLATFORM_PAID_PRED,
    "self": _SELF_PAID_PRED,
    "self_api_key": _SELF_API_KEY_PRED,
}


def get_usage_aggregated(
    user_sub: str | None = None, agent: str | None = None,
    scope: str | None = None, start: str | None = None, end: str | None = None,
    basis: str | None = None,
) -> dict:
    """SUM cost/messages within filters. Returns {total_cost, total_messages, record_count}.

    ``basis`` classifies user-scoped rows by who paid (see the predicates above):
    ``'platform'`` = borrowed platform credentials only, ``'self'`` = the user's
    own subscription only, ``'self_api_key'`` = the user's own API keys only,
    ``None`` = grand total (unchanged behaviour, no join).
    """
    basis_pred = _BASIS_PREDS.get(basis) if basis else None
    use_join = basis_pred is not None
    col = "ur." if use_join else ""
    conditions: list[str] = []
    params: list[Any] = []
    if user_sub is not None:
        conditions.append(f"{col}user_sub=%s")
        params.append(user_sub)
    if agent is not None:
        conditions.append(f"{col}agent=%s")
        params.append(agent)
    if scope is not None:
        conditions.append(f"{col}scope=%s")
        params.append(scope)
    if start:
        conditions.append(f"{col}created_at>=%s")
        params.append(start)
    if end:
        conditions.append(f"{col}created_at<%s")
        params.append(end)
    if basis_pred is not None:
        conditions.append(basis_pred)
        from_clause = (
            "usage_records ur"
            " LEFT JOIN execution_layer_subscriptions els ON ur.source_key = els.id"
        )
    else:
        from_clause = "usage_records"
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT COALESCE(SUM({col}cost_usd),0) as total_cost,"
            f" COALESCE(SUM({col}message_count),0) as total_messages,"
            f" COUNT(*) as record_count FROM {from_clause} {where}",
            params,
        ).fetchone()
        return dict(row) if row else {"total_cost": 0, "total_messages": 0, "record_count": 0}


def get_usage_daily(
    user_sub: str | None = None, agent: str | None = None,
    scope: str | None = None, days: int = 30,
) -> list[dict]:
    """Per-day cost breakdown. Returns [{date, cost, messages}, ...]."""
    conditions: list[str] = []
    params: list[Any] = []
    if user_sub is not None:
        conditions.append("user_sub=%s")
        params.append(user_sub)
    if agent is not None:
        conditions.append("agent=%s")
        params.append(agent)
    if scope is not None:
        conditions.append("scope=%s")
        params.append(scope)
    conditions.append("created_at >= (CURRENT_DATE - INTERVAL '1 day' * %s)::text")
    params.append(days)
    where = f"WHERE {' AND '.join(conditions)}"
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT LEFT(created_at, 10) as date,"
            f" COALESCE(SUM(cost_usd),0) as cost,"
            f" COALESCE(SUM(message_count),0) as messages"
            f" FROM usage_records {where}"
            f" GROUP BY LEFT(created_at, 10) ORDER BY LEFT(created_at, 10)",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def get_usage_by_agent(user_sub: str, start: str, end: str) -> list[dict]:
    """Per-agent cost breakdown for a user. Returns [{agent, cost, messages}, ...]."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent, COALESCE(SUM(cost_usd),0) as cost,"
            " COALESCE(SUM(message_count),0) as messages"
            " FROM usage_records WHERE user_sub=%s AND scope='user'"
            " AND created_at>=%s AND created_at<%s"
            " GROUP BY agent ORDER BY cost DESC",
            (user_sub, start, end),
        ).fetchall()
        return [dict(r) for r in rows]


def get_all_users_usage(start: str, end: str) -> list[dict]:
    """All users' usage for admin table. Joins users + usage_records, and the
    serving subscription to split each user's cost into platform-paid (borrowed)
    vs self-paid (own subscription). ``total_cost`` stays the grand total for
    display; ``platform_cost`` drives the limit percentage. The els join is on a
    PK (id) so it's 1:1 — no fan-out / double-counting."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT u.sub, u.email, u.name, u.role,"
            " COALESCE(SUM(ur.cost_usd),0) as total_cost,"
            f" COALESCE(SUM(CASE WHEN {_PLATFORM_PAID_PRED} THEN ur.cost_usd ELSE 0 END),0) as platform_cost,"
            f" COALESCE(SUM(CASE WHEN {_SELF_PAID_PRED} THEN ur.cost_usd ELSE 0 END),0) as self_cost,"
            " COALESCE(SUM(ur.message_count),0) as message_count"
            " FROM users u"
            " LEFT JOIN usage_records ur"
            "   ON ur.user_sub=u.sub AND ur.scope='user'"
            "   AND ur.created_at>=%s AND ur.created_at<%s"
            " LEFT JOIN execution_layer_subscriptions els ON ur.source_key = els.id"
            " GROUP BY u.sub, u.email, u.name, u.role"
            " ORDER BY platform_cost DESC, total_cost DESC",
            (start, end),
        ).fetchall()
        return [dict(r) for r in rows]


def get_agent_activity_counts(start: str, end: str, viewer_sub: str,
                              shared_agents: list[str],
                              own_work_agents: list[str] | None = None) -> dict[str, dict]:
    """Per-agent activity volume for the agents-map heat, as ``viewer_sub``
    may see it: {agent: {messages, records}}. A row counts when it is the
    agent's own work (``scope='agent'``), the viewer's own, or a chat turn
    of an agent in ``shared_agents`` (the viewer's Shared-only agents, whose
    one history every member reads although a person's turn there is
    written ``scope='user'`` under whoever paid); another person's personal
    work, a user-scope task on a Shared-only agent included, never warms
    the map. usage_records is the deliberate heat source: it is
    small (rollup rows) and indexed by (agent, scope, created_at);
    chat_messages is the highest-cardinality table in the schema and has
    no timestamp index, so it must NOT back this. ``own_work_agents`` names
    the agents whose own work (``scope='agent'``) the viewer sees, the editor
    tier; None = every agent's."""
    own = "scope = 'agent'" if own_work_agents is None else "(scope = 'agent' AND agent = ANY(%s))"
    params: list = [start, end] + ([] if own_work_agents is None else [list(own_work_agents)])
    params += [viewer_sub, list(shared_agents)]
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent, COALESCE(SUM(message_count),0) AS messages,"
            " COUNT(*) AS records"
            " FROM usage_records WHERE created_at>=%s AND created_at<%s"
            " AND agent IS NOT NULL AND agent<>''"
            f" AND ({own} OR user_sub = %s"
            "      OR (agent = ANY(%s) AND source_type = 'chat'))"
            " GROUP BY agent",
            params,
        ).fetchall()
        return {r["agent"]: {"messages": r["messages"], "records": r["records"]}
                for r in rows}


def get_usage_by_app(start: str, end: str) -> list[dict]:
    """Unattended spend per app: the usage of
    every run a handler fired (``task_runs.trigger_type='app_handler'``,
    source ``app:<row id>:<handler>``), joined through the run's chat
    (``usage_records.source_id`` is the chat id). Grouped by the row id;
    the caller resolves it to a title. Button presses stay with the person
    who pressed."""
    from services.scheduler import task_kinds
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT split_part(tr.trigger_source, ':', 2) AS app_id,"
            " COALESCE(SUM(ur.cost_usd),0) AS total_cost,"
            " COUNT(DISTINCT tr.id) AS run_count,"
            " COALESCE(SUM(ur.message_count),0) AS message_count"
            " FROM task_runs tr"
            " JOIN usage_records ur ON ur.source_id = tr.chat_id"
            " WHERE tr.trigger_type=%s AND tr.trigger_source LIKE 'app:%%'"
            " AND ur.created_at>=%s AND ur.created_at<%s"
            " GROUP BY app_id ORDER BY total_cost DESC",
            (task_kinds.TRIGGER_APP_HANDLER, start, end),
        ).fetchall()
        return [dict(r) for r in rows]


def get_usage_by_check(start: str, end: str | None = None, *,
                       agent: str | None = None) -> list[dict]:
    """Judge spend per check: the usage ledger of the chats the judge runs
    (``task_runs.task_type='check'``, source ``check:<name>``) use, each
    chat's usage once however many judge runs it holds (a judge and its
    retry share one), grouped by agent and check. ``end`` None reads to
    now, ``agent`` one agent's alone. ``run_count``: the runs whose chat
    spent in the window. The one reader of a judge's spend: the daily cap
    sums it too (``db_checks.judge_spend_today``)."""
    from services.scheduler import task_kinds
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT r.agent AS agent, r.check_name AS check_name,"
            " COALESCE(SUM(u.cost),0) AS total_cost,"
            " SUM(r.runs)::bigint AS run_count,"
            " COALESCE(SUM(u.messages),0)::bigint AS message_count"
            " FROM (SELECT tr.agent, split_part(tr.trigger_source, ':', 2) AS check_name,"
            "  tr.chat_id, COUNT(*) AS runs FROM task_runs tr"
            "  WHERE tr.task_type=%s AND tr.trigger_source LIKE 'check:%%'"
            "  AND (%s::text IS NULL OR tr.agent=%s)"
            "  GROUP BY tr.agent, check_name, tr.chat_id) r"
            " JOIN (SELECT source_id, SUM(cost_usd) AS cost, SUM(message_count) AS messages"
            "  FROM usage_records WHERE created_at>=%s AND (%s::text IS NULL OR created_at<%s)"
            "  GROUP BY source_id) u ON u.source_id = r.chat_id"
            " GROUP BY r.agent, r.check_name ORDER BY total_cost DESC",
            (task_kinds.RUN_CHECK, agent, agent, start, end, end),
        ).fetchall()
        return [dict(r) for r in rows]


def get_all_agents_usage(start: str, end: str) -> list[dict]:
    """Agent-scoped usage aggregated per agent."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent, COALESCE(SUM(cost_usd),0) as total_cost,"
            " COUNT(*) as record_count"
            " FROM usage_records WHERE scope='agent'"
            " AND created_at>=%s AND created_at<%s"
            " GROUP BY agent ORDER BY total_cost DESC",
            (start, end),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Usage limits
# ---------------------------------------------------------------------------

def upsert_usage_limit(limit_type: str, target: str, period: str,
                       cost_limit_usd: float | None, updated_by: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO usage_limits (limit_type, target, period, cost_limit_usd, updated_at, updated_by)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT(limit_type, target, period)
               DO UPDATE SET cost_limit_usd=EXCLUDED.cost_limit_usd,
                             updated_at=EXCLUDED.updated_at,
                             updated_by=EXCLUDED.updated_by""",
            (limit_type, target, period, cost_limit_usd, now, updated_by),
        )
        conn.commit()


def delete_usage_limit(limit_type: str, target: str, period: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM usage_limits WHERE limit_type=%s AND target=%s AND period=%s",
            (limit_type, target, period),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_usage_limits_for_target(limit_type: str, target: str) -> int:
    """Remove every period's row of one (limit_type, target). Returns the count."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM usage_limits WHERE limit_type=%s AND target=%s",
            (limit_type, target),
        )
        conn.commit()
        return cur.rowcount or 0


def get_usage_limit(limit_type: str, target: str, period: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM usage_limits WHERE limit_type=%s AND target=%s AND period=%s",
            (limit_type, target, period),
        ).fetchone()
        return dict(row) if row else None


def get_usage_limits_all() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM usage_limits ORDER BY limit_type, target, period"
        ).fetchall()
        return [dict(r) for r in rows]


def get_usage_limits_for_target(limit_type: str, target: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM usage_limits WHERE limit_type=%s AND target=%s",
            (limit_type, target),
        ).fetchall()
        return [dict(r) for r in rows]

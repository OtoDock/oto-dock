"""The rows a pump's turn writes beside its live stream, built off the pump: the turn's blocks
as the writer's rows, the open-turn row, the usage rows and the pool binding they bill to."""

import json
import logging

import psycopg

from core.events import artifact_events
from storage import database as task_store
from storage.chat import open_turns
from ws import wire_events as wire

logger = logging.getLogger("otodock")


def _open_turn_row(chat_id: str, token: str, session_id: str, kind: str, run_id: str,
                   plan: str, typist: str = "") -> None:
    """The turn's open-turn row with what a continue of it needs: who the
    session runs as (its own security context, never a caller's word), its
    mode, its machine and who typed the turn ('' nobody). Synchronous: the
    chat's lane."""
    from core.session import session_state
    ctx = session_state.get_session_security(session_id) if session_id else None
    username = getattr(ctx, "username", "") or ""
    open_turns.open_turn(
        chat_id, token, session_id, kind=kind, run_id=run_id, plan=plan,
        person=(task_store.get_user_sub_by_username(username) or "") if username else "",
        mode=session_state.recorded_session_mode(session_id) if session_id else "",
        machine_id=getattr(getattr(ctx, "placement", None), "machine_id", "") or "",
        cap=getattr(ctx, "role_cap", "") or "", typist=typist,
    )


def _serialize_turn_rows(blocks: list[dict]) -> list[tuple[str, str, str, str]]:
    """``(role, content, event_type, event_data)`` rows for the writer, built
    ON THE LOOP: the block dicts are shared with live_state and keep changing
    afterwards (a plan_review action, badge flags), and json.dumps on a worker
    thread while the loop mutates one would raise mid-insert. The meeting
    badge lookup is an agent_store cache read."""
    rows: list[tuple[str, str, str, str]] = []
    for block in blocks:
        artifact = artifact_events.kind_of(block["type"])
        if artifact is not None and not artifact.saved:
            # A transient transcode skeleton — never persisted. If a turn
            # ends while a transcode is still running, the placeholder is
            # dropped rather than frozen into history (the table says which
            # kinds; every non-artifact block is a row).
            continue
        if block["type"] == wire.LIVE_TEXT:
            meeting_agent = block.get("_meeting_agent")
            meta: dict = {"note": True} if block.get("note") else {}
            if meeting_agent:
                from storage.agents import agent_store
                ad = agent_store.get_agent(meeting_agent)
                meta.update({
                    "agent_slug": meeting_agent,
                    "agent_display_name": (ad or {}).get("display_name", meeting_agent),
                    "agent_color": (ad or {}).get("color", ""),
                    "badge": "meeting",
                })
            rows.append(("assistant", block["content"], "", json.dumps(meta) if meta else ""))
        else:
            stored = block
            if artifact is not None and any(k in block for k in artifact_events.LIVE_ONLY_KEYS):
                stored = {k: v for k, v in block.items() if k not in artifact_events.LIVE_ONLY_KEYS}
            rows.append(("event", "", block["type"], json.dumps(stored)))
    return rows


def _stored_binding(session_id: str) -> dict | None:
    """The session's persisted pool binding, None when it has none or the
    read failed (the usage then goes to ``default``, as before)."""
    from storage.billing import subscription_store
    try:
        row = subscription_store.get_session_binding(session_id)
    except psycopg.Error:
        logger.debug("usage snapshot: subscription lookup failed", exc_info=True)
        return None
    return row if isinstance(row, dict) else None


def usage_scope(chat_row: dict, source_type: str, session_id: str) -> str:
    """The scope a turn of this chat writes its usage under, by what drives
    its session: a run's by who pays for the run, a call's the agent's, a
    meeting's the meeting's own, any other turn's the agent's on a Shared-only
    agent and in a chat lane the agent works in as itself (``lane_scope``),
    the person's elsewhere. For a row no send opened a pump for (a
    captured wake, a fee between turns). The run is the session's newest one,
    the chat's newest where no run names the session. Synchronous: the DB
    executor or the chat's lane."""
    from core.session import session_kind
    from core.session.visibility import (
        SCOPE_AGENT,
        SCOPE_USER,
        is_shared_only,
        lane_scope,
    )
    chat_id = chat_row.get("id") or ""
    if source_type == session_kind.PHONE.source_type:
        return SCOPE_AGENT
    if source_type == session_kind.TASK.source_type:
        from core.config import spender
        run = task_store.get_run_by_session(session_id) or task_store.get_run_for_chat(chat_id)
        return spender.run_bucket((run or {}).get("id") or "")
    if source_type == session_kind.MEETING.source_type:
        meeting = task_store.get_active_meeting_for_chat(chat_id)
        if meeting:
            return meeting["scope"]
    if is_shared_only(chat_row.get("agent") or "") or lane_scope(chat_row) == SCOPE_AGENT:
        return SCOPE_AGENT
    return SCOPE_USER


async def read_scope(pump) -> None:
    """Whose usage a pump's turn is (``usage_scope``), read as the first step
    of its producer: no await stands between the chat's lookup and the pump's
    registration. The pump opens with the agent's scope and, unread, keeps it,
    which a known payer's row leaves for theirs."""
    from core.session import session_kind
    from core.session.session_state import get_session_client_type
    from core.session.visibility import runs_as_chat
    from storage.pg import run_db

    def _read() -> str:
        chat = task_store.get_chat(pump.chat_id) or {}
        kind = session_kind.driver_source_type(get_session_client_type(pump.session_id), chat,
                                               as_chat=runs_as_chat(chat))
        return usage_scope(chat, kind, pump.session_id)
    try:
        pump.scope = await run_db(_read)
    except Exception:
        logger.exception("chat=%s: whose usage the turn is was not read", pump.chat_id[:8])


def usage_owner(chat_row: dict, chat_id: str, *, scope: str, source_type: str,
                payer: str | None) -> dict:
    """Whose usage a row of this chat is, and where it came from."""
    owner = {
        "user_sub": chat_row.get("user_sub"),
        "agent": chat_row.get("agent", ""),
        "scope": scope,
        "source_type": source_type,
        "source_id": chat_id,
    }
    # Agent scope must mean platform-paid. A Shared-only agent's human
    # chat mounts agent scope but runs on the interacting USER's
    # subscription (the chat row's owner is the synthetic agent::{slug},
    # not a person) — bill it to the payer so it lands in their Usage
    # tab, not the agent bucket. Platform-paid sources (tasks, phone,
    # meetings, service sessions) acquire agent-scope and have no payer,
    # so they are untouched.
    if scope == "agent" and payer:
        owner["user_sub"] = payer
        owner["scope"] = "user"
    return owner


def meeting_rows(chat_row: dict, snap: dict, *, provider: str, model: str) -> list[dict]:
    """A meeting's turns as usage rows, one per (account, payer) that served
    a speaker (``_meeting_cost_by_account``): the account is the row's
    ``source_key``, so its card, its cap and the pool's choice count them.
    A payer the event names moves the row to that person; an empty one is
    the shared subscriptions and an unknown one (``None``) changes nothing,
    so neither moves an agent's row to a person."""
    rows = []
    for (account, payer), cost in (snap.get("meeting_cost_by_account") or {}).items():
        owner = usage_owner(chat_row, snap["chat_id"], scope=snap["scope"],
                            source_type=snap["source_type"], payer=snap["payer"])
        if payer:
            owner = {**owner, "user_sub": payer, "scope": "user"}
        rows.append({**owner, "cost_usd": round(cost, 6), "input_tokens": 0, "output_tokens": 0,
                     "cache_read": 0, "cache_write": 0, "message_count": 0,
                     "provider": provider, "model": model, "source_key": account or "default"})
    return rows


def tool_account(session_id: str, mcp: str) -> str:
    """Whose account a session's tool runs on: the owner's sub of the
    account its bundle was built on (``mcp_broker.SecretBundle.account``),
    "" for a tool with none, which runs on the platform's or the agent's
    key. ``mcp``: the tool's name in the registry, or its server's."""
    if not session_id:
        return ""
    from core.credentials import mcp_broker
    from services.mcp import mcp_registry
    manifest = mcp_registry.get_all_manifests().get(mcp)
    bundle = mcp_broker.get(session_id, (manifest.server_name or manifest.name) if manifest else mcp)
    # An owner's sub may hold a bar, a label never does (``account_text``).
    return (getattr(bundle, "account", "") or "").rpartition("|")[0]


def fee_person_of(pump) -> str:
    """The person a paid call of ``pump``'s turn is made for: who typed the
    turn, else the typist of the lane its run is ("" nobody). The one rule a
    fee's person follows, in the turn (``_charge_mcp_tool``) and in the job
    the call goes on as (``turn_holder.call_person``)."""
    return pump.typed_by or pump.fee_person


def fee_owner(owner: dict, *, person: str, account: str) -> dict:
    """The owner of a tool's fee row, and so whose limit it counts in.
    ``owner`` is whose usage the session's turn is (``usage_owner``),
    ``person`` the one the call was made for when that is known (the
    sender of the message it answers, a lane's typist, a job's person), and
    ``account`` whose account the tool ran on (``tool_account``). The fee
    is that person's, else the owner's when the owner is a person, and it
    counts in their limit unless their own account paid (``db_usage``'s
    ``TOOL_LENT``, ``TOOL_OWN``). With no person it stays the agent's."""
    from core.session.visibility import SCOPE_USER
    who = person or (owner.get("user_sub") or "" if owner.get("scope") == SCOPE_USER else "")
    if not who:
        return {**owner, "source_key": task_store.TOOL_LENT}
    return {**owner, "user_sub": who, "scope": SCOPE_USER,
            "source_key": task_store.TOOL_OWN if account == who else task_store.TOOL_LENT}


def fee_row(owner: dict, provider: str, model: str, cost: float) -> dict:
    """The usage row of a tool's fee: money, and no subscription's use (it
    names none, so it counts in no account's window). Its ``source_key`` is
    the owner's (``fee_owner``): who paid the tool's vendor."""
    return {
        **owner,
        "cost_usd": round(cost, 6),
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read": 0,
        "cache_write": 0,
        "message_count": 0,
        "provider": provider,
        "model": model,
    }


def _record_usage(chat_row: dict, snap: dict) -> None:
    """Record one usage_records row for the LLM + one per (provider, model)
    for any per-tool MCP costs accumulated this turn — from the cost job, on
    the DB executor, with the pump's values snapshotted on the loop.

    The LLM row is always written (even at $0 cost) so token counts and the
    message_count survive — analytics depends on them. MCP rows are only
    written when their cost is positive.
    """
    try:
        from config import get_model_provider
        from services.billing import usage_service

        chat_model = chat_row.get("model", "")
        llm_provider = get_model_provider(chat_model) or "anthropic"
        llm_cost = max(0.0, round(snap["llm_cost_delta"], 6))

        common = usage_owner(chat_row, snap["chat_id"], scope=snap["scope"],
                             source_type=snap["source_type"], payer=snap["payer"])
        meeting = meeting_rows(chat_row, snap, provider=llm_provider, model=chat_model)
        llm_cost = max(0.0, round(llm_cost - sum(row["cost_usd"] for row in meeting), 6))

        rows: list[dict] = [*meeting, {
            **common,
            "cost_usd": llm_cost,
            "input_tokens": snap["input_tokens"],
            "output_tokens": snap["output_tokens"],
            "cache_read": snap["cache_read"],
            "cache_write": snap["cache_write"],
            "message_count": 1,
            "provider": llm_provider,
            "model": chat_model,
            "source_key": snap["sub_id"],
        }]
        rows.extend(fee_row(fee_owner(common, person=person, account=account), provider, model, cost)
                    for (provider, model, person, account), cost in snap["mcp_cost_by_key"].items()
                    if cost > 0)

        usage_service.record_turn_usage(rows)
    except (ImportError, psycopg.Error) as e:
        logger.error("Failed to record usage: %s", e)

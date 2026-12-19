"""Codex event translator — CodexEvent notifications -> CommonEvent stream.

Converts the codex app-server's item/turn JSON-RPC notifications into the
platform's CommonEvent stream so the ChatStreamPump processes Codex turns
identically to CLI or Direct LLM events. Split out of layer.py; layer.py
re-exports CodexEventTranslator (and _codex_tool_summary) for back-compat.
"""

import logging

import config as app_config
from core.events import turn_ending
from core.events.bg_command_state import get_bg_command_registry, shorten_label
from core.events.common_events import (
    BG_COMMAND_END,
    BG_COMMAND_START,
    CONTEXT_COMPACT,
    DONE,
    ERROR,
    GOAL_UPDATE,
    METADATA,
    SUBAGENT_END,
    SUBAGENT_START,
    TEXT,
    THINKING,
    TODO_UPDATE,
    TOOL_ANSWER,
    TOOL_INPUT,
    TOOL_RESULT,
    TOOL_USE,
    CommonEvent,
    note_mark,
)
from core.layers.codex import tool_names
from core.layers.codex.codex_approvals import platform_line
from core.layers.codex.events import CodexEvent
from core.layers.codex.helpers import will_retry
from core.layers.codex.usage import CodexReports
from storage.pg import run_db_fast

logger = logging.getLogger("codex-layer")


def _model_rates(model: str) -> tuple[float, float, float, float]:
    """A Codex model's per-1M rates. Store reads."""
    return app_config.get_model_pricing(model, app_config.get_model_provider(model))


def _codex_tool_summary(item_type: str, item: dict) -> str:
    """One-line summary for inline tool display in the dashboard."""
    if item_type == "commandExecution":
        cmd = item.get("command", "")
        return cmd[:100] + ("..." if len(cmd) > 100 else "")
    if item_type == "fileChange":
        changes = item.get("changes", [])
        names = [c.get("path", "").rsplit("/", 1)[-1] for c in changes[:3]]
        suffix = f" +{len(changes) - 3}" if len(changes) > 3 else ""
        return ", ".join(names) + suffix
    if item_type == "mcpToolCall":
        return f"{item.get('server', '')}/{item.get('tool', '')}"
    if item_type == "webSearch":
        q = item.get("query", "")
        return q if isinstance(q, str) else ""
    return ""


def _as_written(item: dict) -> dict:
    """``item`` with a command shown as the model wrote it: the permission
    gate hands each line to bash in a wrapper (``platform_line``), and the
    card, the record and a background command's label show the line."""
    if item.get("type") == "commandExecution" and isinstance(item.get("command"), str):
        line = platform_line(item["command"])
        if line != item["command"]:
            return {**item, "command": line}
    return item


def mcp_tool_answer(item: dict, tool_id: str) -> dict:
    """The ``TOOL_ANSWER`` data of a completed ``mcpToolCall`` item, for what
    it costs: every completed call has one, with its own arguments, a text or
    none. The main agent's and a sub-agent's alike."""
    server, tool = item.get("server", ""), item.get("tool", "")
    output = _completed_tool_output("mcpToolCall", item)
    text, failed = output if output is not None else ("", bool(item.get("error")))
    given = item.get("arguments")
    return {"tool_id": tool_id, "once": True,
            "name": f"mcp__{server}__{tool}" if server and tool else "mcp_tool",
            "is_error": failed, "tool_input": {} if given is None else given, "answer": text}


def _completed_tool_output(item_type: str, item: dict) -> "tuple[str, bool] | None":
    """``(output_text, is_error)`` from a completed ThreadItem, or None when
    the type carries none. Field names verified against a live app-server
    probe (codex 0.142.5) + codex-rs app-server-protocol v2 ``item.rs``:
    commandExecution ``aggregatedOutput``/``exitCode``/``status``; fileChange
    ``changes[{path, kind.type, diff}]``/``status``; mcpToolCall
    ``result.content[]`` (MCP content blocks) or ``error.message``. webSearch
    and dynamicToolCall completions carry nothing to show (we register no
    dynamic tools). The raw text is capped pump-side (one truncation policy
    for headless + both interactive tailers)."""
    if item_type == "commandExecution":
        failed = item.get("status") == "failed"
        body = item.get("aggregatedOutput") or ""
        if not body and failed:
            exit_code = item.get("exitCode")
            body = f"(exit {exit_code})" if exit_code is not None else "(failed)"
        return (body, failed) if body else None
    if item_type == "fileChange":
        parts: list[str] = []
        for ch in item.get("changes") or []:
            kind = ((ch.get("kind") or {}).get("type") or "update")
            parts.append(f"{kind} {ch.get('path', '')}")
            diff = ch.get("diff") or ""
            if diff:
                parts.append(diff)
        body = "\n".join(parts)
        return (body, item.get("status") == "failed") if body else None
    if item_type == "mcpToolCall":
        err = item.get("error") or {}
        if err.get("message"):
            return err["message"], True
        result = item.get("result") or {}
        texts = [
            blk.get("text", "")
            for blk in (result.get("content") or [])
            if isinstance(blk, dict) and blk.get("type") == "text"
        ]
        body = "\n".join(t for t in texts if t)
        if not body and result.get("structuredContent") is not None:
            import json as _json
            body = _json.dumps(result["structuredContent"], indent=1)
        # A tool's own refusal comes back as a result with the MCP error flag:
        # it failed, so it costs nothing.
        failed = item.get("status") == "failed" or result.get("isError") is True
        if failed:
            return body or "(failed)", True
        return (body, False) if body else None
    return None

# The MCP content block kinds that carry bytes (the MCP schema's words).
_MCP_FILE_BLOCKS = ("image", "resource")


def _completed_tool_files(item: dict) -> list[dict]:
    """A completed ``mcpToolCall``'s image blocks and embedded resources
    (MCP content blocks, as the server sent them). The pump hands them to
    ``services/mcp/result_files.keep``, which keeps them only for a tool its
    MCP opts in, and pops them before any frame or record sees them."""
    if item.get("error"):
        return []
    result = item.get("result") or {}
    return [
        blk for blk in (result.get("content") or [])
        if isinstance(blk, dict) and blk.get("type") in _MCP_FILE_BLOCKS
    ]


# turn.status values that terminate a turn without success.
_TURN_PLAN_STATUS = {"pending": "pending", "inProgress": "in_progress",
                     "completed": "completed"}

# CollabAgentStatus buckets (codex 0.120.0). A collab sub-agent is "active"
# while pending/running and "terminal" once it finishes; the translator diffs
# ``agentsStates`` against these to emit SUBAGENT_START / SUBAGENT_END.
_COLLAB_ACTIVE = frozenset({"pendingInit", "running"})
_COLLAB_TERMINAL = frozenset(
    {"completed", "errored", "shutdown", "interrupted", "notFound"})

# ServerNotification methods that carry no pump-visible signal (suppressed).
# turn/started and item/commandExecution/terminalInteraction are handled in
# translate() (turn-start hygiene / background-terminal yield detection);
# outputDelta stays suppressed — the pill shows final output, CLI parity.
_SUPPRESSED_METHODS = frozenset({
    "thread/started", "thread/status/changed",
    "mcpServer/startupStatus/updated", "mcpServer/oauthLogin/completed",
    "item/mcpToolCall/progress", "item/commandExecution/outputDelta",
    "command/exec/outputDelta", "item/fileChange/outputDelta",
    "turn/diff/updated",
    "serverRequest/resolved", "hook/started", "hook/completed",
    "model/rerouted", "account/updated",
    "app/list/updated", "fs/changed", "item/plan/delta",
    "item/reasoning/summaryPartAdded", "deprecationNotice", "configWarning",
    # 0.152+: the daemon announces a provider auth refresh (token rotation)
    # — housekeeping, nothing for the chat.
    "modelProvider/authRecoveryStarted", "modelProvider/authRecoveryCompleted",
    # 0.163+, experimental: the thread's unread marker after every turn (0.166 too).
    "thread/readState/changed",
    # The thread's settings after a change, the app-server's remote-control
    # state, Auto's reviewer items (its stop already ends the turn as
    # tooManyDenials), its strict-review ask, the model's verification and
    # safety buffering, moderation data, a patch's streaming: housekeeping.
    "thread/settings/updated", "remoteControl/status/changed",
    "item/autoApprovalReview/started", "item/autoApprovalReview/completed",
    "autoApprovalReview/strictReviewRequired", "model/verification",
    "model/safetyBuffering/updated", "turn/moderationMetadata",
    "item/fileChange/patchUpdated",
})

# A ``warning`` notification's text: the platform's own hook-trust flag on
# every thread start (DEBUG), what Codex recovers from by itself (INFO: the
# WebSocket transport falling back to HTTPS, a model with no metadata, a
# thread resumed on another model). Any other text is the operator's (a
# hooks file that did not load, a transcript that did not save, code mode
# unavailable) and logs at WARNING. None is chat content.
_OWN_FLAG_WARNING = "`--dangerously-bypass-hook-trust` is enabled"
_RECOVERED_WARNINGS = ("Falling back from WebSockets to HTTPS transport", "Model metadata for",
                       "This session was recorded with model")


# ``MessagePhase`` of an agentMessage written between steps (the preamble
# before a tool call): shown as a progress note. Codex fills the phase when
# the backend does ("callers must treat None as phase unknown").
_COMMENTARY = "commentary"
# ``AgentMessageDelivery`` of a message the model sent while its turn goes on
# (``send_message_to_user_async``, the GPT-6.2 rows): whole at its end, no
# deltas.
_ASYNC_DELIVERY = "async"


# ``TurnError.codexErrorInfo`` values that end a turn for a reason the
# platform names (app-server schema of Codex 0.160.0 to 0.177.4): (reason, detail).
# A limit's detail is Codex's own words. An OpenAI API spend limit (0.172)
# names its scope there (the key, its project or its organisation) and no
# window or reset: the pool rests the key by its rule for such a limit.
_ENDING_INFO = {
    "usageLimitExceeded": (turn_ending.LIMIT, ""),
    "apiKeySpendLimitExceeded": (turn_ending.LIMIT, ""),
    "projectSpendLimitExceeded": (turn_ending.LIMIT, ""),
    "organizationSpendLimitExceeded": (turn_ending.LIMIT, ""),
    "cyberPolicy": (turn_ending.DECLINED, "cyber"),
    "bioPolicy": (turn_ending.DECLINED, "bio"),
    "misalignmentPolicyViolation": (turn_ending.DECLINED, "policy"),
    "tooManyDenials": (turn_ending.DECLINED, turn_ending.DENIALS),   # Guardian's circuit breaker (0.160)
}


def _refused_sign_in(info) -> bool:
    """Whether Codex's error code says the vendor refused the session's
    sign-in: ``unauthorized`` (the token was refused and Codex could not
    renew it itself, which with the platform's blank renewal token is every
    refusal), or a request answered 401, in a rollout's snake case or a
    frame's camel case."""
    if isinstance(info, str):
        return info.lower() == "unauthorized"
    if isinstance(info, dict):
        return any(isinstance(v, dict) and v.get("http_status_code", v.get("httpStatusCode")) == 401
                   for v in info.values())
    return False


def task_complete_ending(payload: dict) -> turn_ending.TurnEnding | None:
    """The typed ending a rollout's ``task_complete`` carries when its turn
    failed, the terminal's twin of ``_error_event``: Codex 0.166 persists a
    turn's error only there (``error.message``, ``error.codex_error_info`` in
    snake case; its ``error`` event is never written to the rollout). A usage
    limit or a policy decline through ``_ENDING_INFO``, a limit notice by its
    words, any other error an ``error`` ending; None for a turn that finished
    clean. No reset rides it: the pool reads the account's (``follow_ending``)."""
    err = payload.get("error")
    if not isinstance(err, dict):
        return None
    message = str(err.get("message") or "")
    info = err.get("codex_error_info", err.get("codexErrorInfo"))
    key = "".join(w if i == 0 else w.title() for i, w in enumerate(info.split("_"))) if isinstance(info, str) else ""
    reason, detail = _ENDING_INFO.get(key, ("", ""))
    if not reason and turn_ending.is_limit_text(message):
        reason = turn_ending.LIMIT
    if not reason:
        return turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=message, sign_in=_refused_sign_in(info))
    return turn_ending.TurnEnding(reason=reason, detail=message if reason == turn_ending.LIMIT else detail)


def _declared_window(minutes) -> str:
    """The declared window (``LayerCapabilities.usage.windows``) a reported
    window length in minutes belongs to; "" when it reports none."""
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
        return ""
    from core.layers.codex.layer import _CODEX_CAPABILITIES
    from services.engines.subscription_windows import spec_for_length
    spec = spec_for_length({s.key: s for s in _CODEX_CAPABILITIES.usage.windows}, minutes * 60)
    return spec.key if spec is not None else ""


class CodexEventTranslator:
    """Translate ``codex app-server`` notifications into CommonEvents.

    The daemon streams JSON-RPC notifications (``item/agentMessage/delta``,
    ``item/started``/``item/completed`` carrying a ``ThreadItem``, ``turn/
    plan/updated``, ``thread/tokenUsage/updated``, ``turn/completed``). One
    instance per session persists across turns (held on the session) so
    ``codex_thread_id`` is emitted once and token state is available at
    turn end. ``event.type`` is the notification *method*; ``event.data`` its
    ``params`` (see :class:`CodexEvent`).
    """

    def _compacted(self) -> None:
        """The summary took the start's data with it (``start_context``);
        where the engine reports the compaction, so every reader of the
        stream gets it. A compaction inside a reply leaves that reply's own
        message, and its recordings, in the conversation."""
        if self._session_id:
            from core.session import start_context
            start_context.reset(self._session_id, keep_sent=True)

    def __init__(self, model: str = "", *, supervised_bg: bool = False,
                 session_id: str = "", supervised_bg_commands: bool = False) -> None:
        self._model = model
        # (model, its rates) as ``read_turn_rates`` found them at the turn's
        # start. A turn the owner did not read for reads at its end.
        self.turn_rates: tuple[str, tuple[float, float, float, float]] | None = None
        # When True (local layer always; remote when the satellite forwards
        # past main-turn end, ≥0.5.18), background sub-agents still active at
        # main-turn end are NOT swept — a per-thread supervisor emits each
        # one's SUBAGENT_END on real completion. When False (legacy
        # satellites), sweep still-active sub-agents at turn end so their
        # badges can't hang.
        self._supervised_bg = supervised_bg
        # Keys the per-session BackgroundCommandRegistry (badge gate + monitor
        # wait); empty (back-compat default) disables registry feeding.
        self._session_id = session_id
        # When True (local layer always; remote when the satellite forwards
        # past main-turn end, ≥0.5.18): a background terminal still open at
        # turn end stays tracked — its real item/completed (cross-turn via the
        # pump, idle via the session/remote router's OOB hook, lost-event via
        # the drain reconciliation) emits BG_COMMAND_END. When False (legacy
        # satellites — no idle delivery), still-open terminals are resolved to
        # "completed" at every turn end so a badge can never dangle.
        self._supervised_bg_commands = supervised_bg_commands
        # The reset instant and the declared key of the account's reached
        # window (the last rate-limit snapshot), for a usage-limit ending.
        self._limit_resets_at: str = ""
        self._limit_window: str = ""
        # Open commandExecution items with a non-null ``processId`` (the
        # unified_exec session id; non-null ⟺ PTY-backed, background-capable).
        # itemId → {process_id, command, started, swept}: ``started`` once
        # BG_COMMAND_START was emitted, ``swept`` once a turn/completed passed
        # while the item was still open (its completion is then cross-turn).
        self._bg_commands: dict[str, dict] = {}
        # The main thread's usage reports, one per model call, and the calls
        # of the reply under way (emptied at its ``turn/started`` and once
        # priced): a reply costs every call, each priced on its own.
        self._reports = CodexReports()
        self._turn_requests: list[app_config.RequestTokens] = []
        # The last report's prompt, for the context gauge.
        self._last_input = 0
        self._ctx_window: int | None = None
        # Armed by a compaction (auto or manual, item or legacy notification):
        # the NEXT tokenUsage carries the post-compaction prompt size, which
        # the context gauge must show without waiting for the next turn to
        # complete — a compaction landing at/after turn end otherwise leaves
        # the gauge (and chats.context_used) at the pre-compaction number.
        self._await_post_compact_usage = False
        # itemIds whose text/thinking streamed via delta notifications, so the
        # item/completed fallback only fires when nothing streamed.
        self._streamed_text: set[str] = set()
        self._streamed_reasoning: set[str] = set()
        # Reasoning items whose start was seen and whose end was not, and
        # the summary part each last streamed (a new part gets a paragraph
        # break: the parts carry none).
        self._open_reasoning: set[str] = set()
        self._reasoning_part: dict[str, int] = {}
        # agentMessage ids that started as commentary: their text streams as
        # a progress note (TEXT with ``note``), still text for every reader.
        self._note_items: set[str] = set()
        self._late_phase_logged = False
        self._emitted_thread_id = False
        # Collab sub-agents seen this turn: agentId -> {started, ended, desc}.
        # Diffed from collabAgentToolCall ``agentsStates`` (0.5).
        self._subagents: dict[str, dict] = {}
        # Tombstone of agent ids that have already finished (this session). A
        # later turn can reference an already-completed sub-agent (e.g. the agent
        # ``wait_agent``s / "closes" it in the review-nudge turn) — its agentsStates
        # reappears in a collabAgentToolCall, and since finished agents are dropped
        # from _subagents, _handle_collab would treat it as NEW and re-emit a
        # spurious SUBAGENT_START (a phantom badge). The tombstone makes a finished
        # agent stay finished. Agent ids are UUIDs → bounded growth.
        self._resolved_subagents: set[str] = set()
        # One warning per session for a malformed thread/goal/updated shape —
        # goal notifications can repeat every turn and must never spam the log.
        self._goal_warned = False
        # Main thread id, captured from its first turn/started. The daemon
        # multiplexes spawned sub-agent threads onto the same connection; we
        # suppress every notification tagged with a different threadId so a
        # sub-agent's internal stream never leaks into the main agent's output
        # (or ends the main turn). See translate().
        self._main_thread_id: str | None = None

    def translate(self, event: CodexEvent) -> list[CommonEvent]:
        method = event.type
        params = event.data

        # Multi-agent thread demux. The daemon streams the MAIN thread's
        # notifications AND each spawned sub-agent thread's notifications over the
        # one connection — every per-turn/per-item notification carries a
        # ``threadId`` (verified vs 0.120.0: items, deltas, reasoning, turn/*,
        # tokenUsage, error all do). Capture the main thread id from its first
        # ``turn/started`` (sub-agents are spawned later, mid-turn), then SUPPRESS
        # any notification tagged with a different threadId: a sub-agent's own
        # reasoning / messages / token usage / turn-completion must NOT surface as
        # the main agent's text or end the main turn. The sub-agent LIFECYCLE is
        # tracked instead from the MAIN thread's ``collabAgentToolCall`` items
        # (whose ``agentsStates`` is the authoritative per-agent snapshot).
        tid = params.get("threadId") if isinstance(params, dict) else None
        if tid:
            if not self._main_thread_id and method == "turn/started":
                self._main_thread_id = tid
            if self._main_thread_id and tid != self._main_thread_id:
                return []

        if method == "item/agentMessage/delta":
            item_id = params.get("itemId", "")
            delta = params.get("delta", "")
            if delta:
                self._streamed_text.add(item_id)
                # Text streaming while a background-capable command is still
                # open ⇒ the model yielded past it (unified_exec yield window):
                # light its badge now, not at the turn-end sweep.
                return self._start_open_bg_commands() + [
                    self._text_event(delta, note=item_id in self._note_items)]
            return []

        if method in ("item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
            item_id = params.get("itemId", "")
            delta = params.get("delta", "")
            if delta:
                part = params.get("summaryIndex")
                if isinstance(part, int) and not isinstance(part, bool):
                    last = self._reasoning_part.get(item_id)
                    self._reasoning_part[item_id] = part
                    if last is not None and part > last and item_id in self._streamed_reasoning:
                        delta = "\n\n" + delta
                self._streamed_reasoning.add(item_id)
                return self._start_open_bg_commands() + [
                    CommonEvent(type=THINKING, data={"phase": "delta", "text": delta})]
            return []

        if method == "item/commandExecution/terminalInteraction":
            # The model polled/wrote to a background terminal — proof it
            # yielded past that command. Idempotent: START once per item. Also
            # the first place the unified_exec ``processId`` reliably appears
            # on this wire (the approval-path ``item/started`` is synthesized
            # with ``processId: null`` on 0.145.0): bind it for the drain's
            # backgroundTerminals/list reconciliation.
            rec = self._bg_commands.get(params.get("itemId", ""))
            if rec is not None:
                rec["process_id"] = params.get("processId") or rec["process_id"]
                if not rec["started"]:
                    return [self._bg_command_start_event(params["itemId"], rec)]
            return []

        if method == "item/started":
            return self._on_item_started(_as_written(params.get("item", {})))

        if method == "item/completed":
            return self._on_item_completed(_as_written(params.get("item", {})))

        if method == "turn/plan/updated":
            todos = [
                {"content": s.get("step", ""),
                 "status": _TURN_PLAN_STATUS.get(s.get("status", ""), "pending")}
                for s in params.get("plan", [])
            ]
            # persist_block: codex's update_plan has no tool-path block (unlike
            # claude's TodoWrite), so the pump persists a TodoWrite-shaped block
            # for history rehydration of the checklist panel.
            return [CommonEvent(type=TODO_UPDATE, data={"todos": todos, "persist_block": True})]

        if method == "thread/goal/updated":
            return self._on_goal_updated(params)

        if method == "thread/goal/cleared":
            return [CommonEvent(type=GOAL_UPDATE, data={"cleared": True})]

        if method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage", {})
            call = usage.get("last", {}) or {}
            # Every report since the reply's turn/started is one of its calls
            # (a resumed process repeats the thread's last report before it),
            # or since this translator's start when it saw none: a session
            # re-adopted after a restart replays what its machine kept.
            request = self._reports.take(
                total=(usage.get("total") or {}).get("totalTokens"),
                input_tokens=int(call.get("inputTokens", 0) or 0),
                cached=int(call.get("cachedInputTokens", 0) or 0),
                cache_write=int(call.get("cacheWriteInputTokens", 0) or 0),
                output=int(call.get("outputTokens", 0) or 0))
            if request is not None:
                self._turn_requests.append(request)
            self._last_input = int(call.get("inputTokens", 0) or 0)
            self._ctx_window = usage.get("modelContextWindow")
            if self._await_post_compact_usage:
                self._await_post_compact_usage = False
                post = self._last_input
                if post > 0:
                    # Gauge-only phase: moves the live counter (and the
                    # persisted chat context) to the compacted size — no chip.
                    return [CommonEvent(type=CONTEXT_COMPACT, data={
                        "phase": "usage", "post_tokens": post,
                        "context_max": int(self._ctx_window or 0),
                    })]
            return []

        if method == "thread/compacted":
            # Legacy compaction notification (pre-0.142 daemons; the v2
            # app-server now swallows it — the canonical signal is the
            # contextCompaction ITEM handled in _on_item_completed). Same
            # first-class contract as the Claude layer's compact lift.
            self._await_post_compact_usage = True
            self._compacted()
            return [CommonEvent(type=CONTEXT_COMPACT, data={
                "phase": "completed", "trigger": "auto",
            })]

        if method == "turn/started":
            self._turn_requests = []
            # Turn-start hygiene: drop background-terminal candidates the drain
            # already resolved out-of-band (no longer pending in the registry)
            # while keeping cross-turn pending ones — a background terminal
            # routinely outlives the turn that spawned it.
            if self._bg_commands and self._session_id:
                reg = get_bg_command_registry(self._session_id)
                live = reg.spawned - reg.completed
                self._bg_commands = {
                    iid: rec for iid, rec in self._bg_commands.items()
                    if not rec["started"] or iid in live
                }
            return []

        if method == "turn/completed":
            return self._on_turn_completed(params.get("turn", {}))

        if method == "error":
            err = params.get("error", {}) or {}
            if will_retry(params):
                # Codex retries it and goes on: the turn is not over.
                logger.info("Codex: retrying after %s", err.get("message", "an error"))
                return []
            # Codex sends the final error ahead of the failed turn/completed,
            # and the pump ends at the first ERROR: the calls are priced here.
            return self.unpriced_cost() + [self._error_event(err, "Codex error")]

        if method == "account/rateLimits/updated":
            # The account's own window state. Recorded for the pool on a
            # side channel and never emitted: CommonEvents reach the chat,
            # and a pool account's usage is not the chatting user's business.
            self._record_rate_limits(params)
            return []

        if method in _SUPPRESSED_METHODS:
            return []

        if method == "guardianWarning":
            # Auto's reviewer on its own decision, a timeout or a failure:
            # the operator's, never chat content.
            logger.info("Codex reviewer: %s", str((params or {}).get("message") or "")[:300])
            return []

        if method == "windows/worldWritableWarning":
            # Folders a Windows machine's sandbox cannot protect.
            p = params if isinstance(params, dict) else {}
            logger.warning("Codex sandbox: world-writable folders it cannot protect: %s "
                           "(and %s more%s)", ", ".join(str(x) for x in (p.get("samplePaths") or [])[:5]),
                           p.get("extraCount", 0), "; the scan failed" if p.get("failedScan") else "")
            return []

        if method == "warning":
            message = str((params or {}).get("message") or "") if isinstance(params, dict) else ""
            level = (logging.DEBUG if message.startswith(_OWN_FLAG_WARNING)
                     else logging.INFO if message.startswith(_RECOVERED_WARNINGS)
                     else logging.WARNING)
            logger.log(level, "Codex warning: %s", message[:300])
            return []

        logger.debug("Codex translator: unhandled notification %s", method)
        return []

    def _error_event(self, err: dict, fallback: str) -> CommonEvent:
        """The turn's ERROR: a typed ending when ``codexErrorInfo`` names a
        usage limit or a policy decline, a plain error otherwise."""
        message = err.get("message") or fallback
        error_info = err.get("codexErrorInfo")
        reason, detail = _ENDING_INFO.get(error_info if isinstance(
            error_info, str) else "", ("", ""))
        if not reason:
            # The engine's own error: the daemon stays warm, the ending
            # names the reason and carries Codex's words.
            ending = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=message,
                                            sign_in=_refused_sign_in(error_info))
            return CommonEvent(type=ERROR, data={"message": ending.line(),
                                                 "ending": ending.as_dict()})
        ending = turn_ending.TurnEnding(
            reason=reason,
            resets_at=self._limit_resets_at if reason == turn_ending.LIMIT else "",
            detail=message if reason == turn_ending.LIMIT else detail,
            window=self._limit_window if reason == turn_ending.LIMIT else "",
        )
        return CommonEvent(type=ERROR, data={"message": ending.line(), "ending": ending.as_dict()})

    def _record_rate_limits(self, params) -> None:
        if isinstance(params, dict):
            rate_limits = params.get("rateLimits")
            snapshot = rate_limits if isinstance(rate_limits, dict) else params
            reached = [w for w in (snapshot.get("primary"), snapshot.get("secondary"))
                       if isinstance(w, dict) and (w.get("usedPercent") or 0) >= 100]
            if reached:
                # The account frees when every reached window has reset: the
                # ending names the one that resets last. Both Codex windows are
                # account-wide; each is filed under the declared window its
                # length covers ("" when it reports none).
                last = max(reached, key=lambda w: w.get("resetsAt") or 0)
                self._limit_resets_at = turn_ending.epoch_to_iso(last.get("resetsAt") or 0)
                self._limit_window = _declared_window(last.get("windowDurationMins"))
        if not self._session_id or not isinstance(params, dict):
            return
        from core.layers.codex.usage import record_snapshot_async
        rate_limits = params.get("rateLimits")
        record_snapshot_async(
            self._session_id, rate_limits if isinstance(rate_limits, dict) else params)

    def _on_goal_updated(self, params) -> list[CommonEvent]:
        """``thread/goal/updated`` → GOAL_UPDATE. Wire shape as of 0.142.5:
        params ``{threadId, turnId, goal}`` where the ThreadGoal is
        ``{threadId, objective, status, tokenBudget (nullable), tokensUsed,
        timeUsedSeconds, createdAt, updatedAt}``. ``status`` observed values:
        ``active`` / ``complete`` (binary also defines paused/usageLimited/
        budgetLimited) — a model "mark complete" arrives as an update with
        ``status: complete``, NOT as thread/goal/cleared. A flat params shape
        is tolerated; a malformed one is dropped (logged once per session) —
        goals must never break the event stream.
        """
        try:
            goal = params.get("goal")
            if not isinstance(goal, dict):
                goal = params
            objective = goal.get("objective")
            if not isinstance(objective, str) or not objective:
                raise ValueError("missing objective")
            budget = goal.get("tokenBudget")
            status = goal.get("status")
            data = {
                "objective": objective,
                "status": status if isinstance(status, str) and status else "active",
                "token_budget": int(budget) if budget is not None else None,
                "tokens_used": int(goal.get("tokensUsed") or 0),
                "time_used_seconds": int(goal.get("timeUsedSeconds") or 0),
                "cleared": False,
            }
        except (TypeError, ValueError, AttributeError) as e:
            if not self._goal_warned:
                self._goal_warned = True
                logger.warning(
                    "Codex translator: unrecognized thread/goal/updated shape (%s); ignoring", e)
            return []
        return [CommonEvent(type=GOAL_UPDATE, data=data)]

    # ------------------------------------------------------------------
    # Item lifecycle (item.type discriminates — verified ThreadItem union)
    # ------------------------------------------------------------------

    def _on_item_started(self, item: dict) -> list[CommonEvent]:
        item_id = item.get("id", "")
        item_type = item.get("type", "")

        # The user's own message echoes back as a userMessage item — suppress
        # (we persist the user turn ourselves).
        if item_type == "userMessage":
            return []

        if item_type == "agentMessage":
            # Text streams via item/agentMessage/delta; a commentary message's
            # as a progress note.
            if item.get("phase") == _COMMENTARY:
                self._note_items.add(item_id)
            return []

        if item_type == "reasoning":
            self._open_reasoning.add(item_id)
            return [CommonEvent(type=THINKING, data={"phase": "start"})]

        if item_type in tool_names.TOOL_ITEM_TYPES:
            tool_name = tool_names.canonical(item_type)
            events = [CommonEvent(type=TOOL_USE, data={"name": tool_name, "tool_id": item_id})]
            summary = _codex_tool_summary(item_type, item)
            if summary:
                events.append(CommonEvent(type=TOOL_INPUT, data={
                    "name": tool_name, "summary": summary, "tool_input": item,
                }))
            if item_type == "commandExecution":
                # EVERY command item is a background candidate. The protocol
                # source says unified_exec items carry ``processId`` from
                # item/started — but on this wire the approval-path started
                # item is SYNTHESIZED with ``processId: null`` and the
                # canonical one is deduped away (0.145.0), so a null
                # processId proves nothing. No badge yet either way: most
                # commands finish inside the yield window and stay a plain
                # Bash card; BG_COMMAND_START fires only on yield evidence
                # (delta / terminalInteraction / turn-end sweep). processId,
                # when it becomes known (terminalInteraction /
                # backgroundTerminals/list), is bound into the rec for drain
                # matching; the registry keys on itemId throughout.
                self._bg_commands[item_id] = {
                    "process_id": item.get("processId"),
                    "command": item.get("command", ""),
                    "started": False, "swept": False,
                }
            return events

        if item_type == "mcpToolCall":
            server, tool = item.get("server", ""), item.get("tool", "")
            tool_name = f"mcp__{server}__{tool}" if server and tool else "mcp_tool"
            events = [CommonEvent(type=TOOL_USE, data={"name": tool_name, "tool_id": item_id})]
            summary = _codex_tool_summary("mcpToolCall", item)
            if summary:
                events.append(CommonEvent(type=TOOL_INPUT, data={
                    "name": tool_name, "summary": summary,
                    "tool_input": item.get("arguments"),
                }))
            return events

        # Collab sub-agents → rich SUBAGENT_START/END (0.5), diffed from the
        # item's ``agentsStates`` (the spawn id/prompt appears on item/completed,
        # so most events fire there — but the handler is safe on both).
        if item_type == "collabAgentToolCall":
            return self._handle_collab(item)

        # Multi-agent v2 lifecycle (ultra / proactive orchestration, 0.144).
        if item_type == "subAgentActivity":
            return self._handle_subagent_activity(item)

        # dynamicToolCall = a client-registered dynamic tool (we register none);
        # render as a generic tool card if one ever appears.
        if item_type == "dynamicToolCall":
            return [CommonEvent(type=TOOL_USE, data={
                "name": item.get("tool", item_type), "tool_id": item_id,
            })]

        if item_type == "plan":
            return []  # prose plan; the checklist arrives via turn/plan/updated

        logger.debug("Codex translator: unhandled item.started type=%r", item_type)
        return []

    def _on_item_completed(self, item: dict) -> list[CommonEvent]:
        item_id = item.get("id", "")
        item_type = item.get("type", "")

        if item_type == "userMessage":
            return []

        if item_type == "contextCompaction":
            # The canonical v2 compaction signal (0.142+: the app-server
            # swallows the deprecated thread/compacted for v2 clients) —
            # auto AND manual compaction both arrive as this item.
            self._await_post_compact_usage = True
            self._compacted()
            return [CommonEvent(type=CONTEXT_COMPACT, data={
                "phase": "completed", "trigger": "auto",
            })]

        if item_type == "agentMessage":
            return self._on_message_completed(item_id, item)

        if item_type == "reasoning":
            return self._on_reasoning_completed(item_id, item)

        if item_type in tool_names.TOOL_ITEM_TYPES:
            data = {"name": tool_names.canonical(item_type), "tool_id": item_id}
            output = _completed_tool_output(item_type, item)
            if output is not None:
                data["result_content"], data["is_error"] = output
            self._record_tool(data["name"], item_id, item, bool(data.get("is_error")))
            events = [CommonEvent(type=TOOL_RESULT, data=data)]
            rec = (self._bg_commands.pop(item_id, None)
                   if item_type == "commandExecution" else None)
            if rec is None or not rec["started"]:
                # Untracked, or the PTY exited inside the yield window (never
                # backgrounded) — today's plain Bash card path, no BG events.
                return events
            status = ("failed" if item.get("status") == "failed"
                      or (item.get("exitCode") or 0) != 0 else "completed")
            if self._session_id:
                get_bg_command_registry(self._session_id).mark_done(
                    item_id, surfaced=not rec["swept"])
            end = CommonEvent(type=BG_COMMAND_END, data={
                "tool_use_id": item_id, "status": status})
            # Cross-turn (swept) arrival: BG_COMMAND_END only — a TOOL_RESULT
            # here would hit the pump's unknown-id fallback, which name-matches
            # "Bash" and attaches the old transcript to a DIFFERENT live Bash
            # card in the later turn.
            return [end] if rec["swept"] else events + [end]

        if item_type == "mcpToolCall":
            server, tool = item.get("server", ""), item.get("tool", "")
            tool_name = f"mcp__{server}__{tool}" if server and tool else "mcp_tool"
            data = {"name": tool_name, "tool_id": item_id}
            output = _completed_tool_output("mcpToolCall", item)
            if output is not None:
                data["result_content"], data["is_error"] = output
            blocks = _completed_tool_files(item)
            if blocks:
                # The session the files belong to: a meeting's pump renders
                # under its own id, the files go to the participant's.
                data["result_blocks"] = blocks
                data["result_session_id"] = self._session_id
            self._record_tool(tool_name, item_id, item, bool(data.get("is_error")))
            return [CommonEvent(type=TOOL_RESULT, data=data),
                    CommonEvent(type=TOOL_ANSWER, data=mcp_tool_answer(item, item_id))]

        # Collab sub-agents: the spawnAgent/completed item carries the new
        # agent id (receiverThreadIds) + its task (prompt) + agentsStates, and
        # wait/completed carries the terminal agentsStates — both diffed here.
        if item_type == "collabAgentToolCall":
            return self._handle_collab(item)

        # Multi-agent v2 lifecycle (ultra / proactive orchestration, 0.144).
        if item_type == "subAgentActivity":
            return self._handle_subagent_activity(item)

        if item_type == "dynamicToolCall":
            return [CommonEvent(type=TOOL_RESULT, data={
                "name": item.get("tool", item_type), "tool_id": item_id,
            })]

        if item_type == "plan":
            return []

        logger.debug("Codex translator: unhandled item.completed type=%r", item_type)
        return []

    @staticmethod
    def _text_event(content: str, *, note: bool) -> CommonEvent:
        """A TEXT event; a progress note carries ``note`` (text for every
        reader, drawn faint by the page)."""
        data: dict = {"content": content}
        if note:
            data["note"] = True
        return CommonEvent(type=TEXT, data=data)

    def _on_message_completed(self, item_id: str, item: dict) -> list[CommonEvent]:
        """An agentMessage's end: the full text only when nothing streamed
        (the fallback), as a note when it started or ends as commentary.
        Commentary known only now went out as plain text: the note mark
        folds it into a note (the pump's open segment, the page's last text
        block)."""
        opened_as_note = item_id in self._note_items
        self._note_items.discard(item_id)
        streamed = item_id in self._streamed_text
        self._streamed_text.discard(item_id)
        phase = item.get("phase")
        if streamed and opened_as_note and phase != _COMMENTARY:
            logger.warning("Codex [%s]: a message that started as commentary ended as %r",
                           self._session_id[:8], phase)
        elif streamed and not opened_as_note and phase == _COMMENTARY:
            if not self._late_phase_logged:
                self._late_phase_logged = True
                logger.info("Codex [%s]: commentary phase arrived only at completion; "
                            "the preamble is folded into a note", self._session_id[:8])
            return [note_mark()]
        text = item.get("text", "")
        if streamed or not text:
            return []
        if item.get("delivery") == _ASYNC_DELIVERY:
            # The pump appends a turn's text to one block: a paragraph of its own.
            text = f"\n\n{text.strip()}\n\n"
        return [self._text_event(text, note=opened_as_note or phase == _COMMENTARY)]

    def _on_reasoning_completed(self, item_id: str, item: dict) -> list[CommonEvent]:
        """A reasoning item's end. Its summary (else its raw content) is sent
        here only when nothing streamed, so a streamed summary never doubles."""
        events: list[CommonEvent] = []
        if item_id not in self._streamed_reasoning:
            parts = [p for p in (item.get("summary") or []) if isinstance(p, str) and p]
            if not parts:
                parts = [p for p in (item.get("content") or []) if isinstance(p, str) and p]
            if parts:
                if item_id not in self._open_reasoning:
                    events.append(CommonEvent(type=THINKING, data={"phase": "start"}))
                events.append(CommonEvent(type=THINKING, data={
                    "phase": "delta", "text": "\n\n".join(parts)}))
        self._streamed_reasoning.discard(item_id)
        self._reasoning_part.pop(item_id, None)
        if item_id in self._open_reasoning or events:
            self._open_reasoning.discard(item_id)
            events.append(CommonEvent(type=THINKING, data={"phase": "end", "text": ""}))
        return events

    def _record_tool(self, tool_name: str, item_id: str, item: dict, is_error: bool) -> None:
        """The Codex app-server placement's ONE ``post_tool`` source
        (session_events): every completed command, patch, web
        search and MCP call, with a patch's paths. No session id (a
        translator built without one) → nothing to record."""
        if not self._session_id:
            return
        tool_input: dict = {}
        if item.get("type") == "fileChange":
            paths = [c.get("path") for c in (item.get("changes") or [])
                     if isinstance(c, dict) and c.get("path")]
            if paths:
                tool_input["_codex_paths"] = paths
        elif item.get("type") == "mcpToolCall" and isinstance(item.get("arguments"), dict):
            tool_input = item["arguments"]
        elif item.get("type") == "commandExecution" and isinstance(item.get("command"), str):
            # The record keeps the command (capped there): a check reads a
            # commit, a push or a build from it.
            tool_input = {"command": item["command"]}
        from core.session import session_events
        session_events.post_tool(
            self._session_id, tool_name, tool_use_id=item_id,
            tool_input=tool_input, is_error=is_error, source="codex-stream",
        )

    def _handle_collab(self, item: dict) -> list[CommonEvent]:
        """Map a ``collabAgentToolCall`` item to SUBAGENT_START / SUBAGENT_END.

        Codex multi-agent collaboration surfaces as ``collabAgentToolCall`` items
        whose ``agentsStates: {agentId: {status, message}}`` is the authoritative
        per-agent snapshot. We diff it, keyed by the agent's thread id (stable —
        also the ``receiverThreadIds`` of the spawn): first sighting active
        (``pendingInit``/``running``) → SUBAGENT_START (description from the spawn
        ``prompt``); first sighting terminal (``completed`` / ``errored`` /
        ``shutdown`` / ``interrupted`` / ``notFound``) → SUBAGENT_END. The snapshot
        is full on every collab item, so this converges regardless of which item
        (spawn vs wait) carries which transition. ``tool_use_id`` is the agent id,
        so the dashboard's existing per-id subagent widgets light up + clear
        individually — no ``fg_agents_complete``.
        """
        events: list[CommonEvent] = []
        # spawnAgent carries the new agent's task in ``prompt`` + its id in
        # ``receiverThreadIds`` — stash the description for the START below.
        prompt = item.get("prompt")
        if prompt:
            for aid in item.get("receiverThreadIds") or []:
                if aid and aid not in self._resolved_subagents:
                    self._subagents.setdefault(aid, {})["desc"] = prompt
        states = item.get("agentsStates")
        if not isinstance(states, dict):
            return events
        for aid, state in states.items():
            if not aid:
                continue
            if aid in self._resolved_subagents:
                continue  # already finished earlier — never re-open its badge
            status = (state or {}).get("status", "")
            rec = self._subagents.setdefault(aid, {})
            if not rec.get("started") and (
                status in _COLLAB_ACTIVE or status in _COLLAB_TERMINAL
            ):
                rec["started"] = True
                events.append(CommonEvent(type=SUBAGENT_START, data={
                    "description": rec.get("desc") or (state or {}).get("message") or "sub-agent",
                    "subagent_type": "general-purpose",
                    # The spawn prompt as tool_input — CLI task_spawn parity, so
                    # the dashboard pill EXPANDS to the full prompt (the collapsed
                    # description line clips it to one line). Absent when the
                    # spawn item didn't carry a prompt (state-message fallback).
                    **({"tool_input": {"prompt": rec["desc"]}} if rec.get("desc") else {}),
                    # Mark every Codex sub-agent as background: a spawned agent runs
                    # on its OWN thread and MAY outlive the main turn, so the badge
                    # must keep spinning past turn end (the dashboard's onDone only
                    # auto-clears NON-background sub-agents). Each one clears on its
                    # own per-agent SUBAGENT_END — which fires DURING the turn for a
                    # foreground (waited) sub, or at REAL completion for a background
                    # one (the supervisor, local) / the turn-end sweep (remote).
                    # Without this the dashboard treated bg subs as foreground and
                    # flipped the badge to "finished" at main-turn end.
                    "run_in_background": True,
                    "tool_use_id": aid,
                }))
            if status in _COLLAB_TERMINAL and not rec.get("ended"):
                rec["ended"] = True
                self._resolved_subagents.add(aid)
                events.append(CommonEvent(type=SUBAGENT_END, data={"tool_use_id": aid}))
        return events

    def _handle_subagent_activity(self, item: dict) -> list[CommonEvent]:
        """Map a multi-agent v2 ``subAgentActivity`` item (0.144 — the shape
        ultra's proactive orchestration emits on SPAWN) to SUBAGENT_START/END.

        The v2 spawn handler emits ``{kind: started, agentThreadId, agentPath}``
        the moment a sub-agent thread starts — BEFORE any ``wait_agent``
        produces a ``collabAgentToolCall`` snapshot — so mapping it here makes
        the badge light up at spawn time. Terminal state still arrives via the
        collab items' ``agentsStates`` (handled in ``_handle_collab``; both
        paths share the ``_subagents``/``_resolved_subagents`` records keyed by
        the agent's thread id, so double STARTs/ENDs can't happen).
        ``interrupted`` ends the badge; ``interacted`` (send_message/followup)
        is a lifecycle no-op. Description falls back to the ``agentPath``'s
        task segment — the richer spawn prompt only rides collab items.
        """
        aid = item.get("agentThreadId") or ""
        if not aid or aid in self._resolved_subagents:
            return []
        kind = item.get("kind", "")
        rec = self._subagents.setdefault(aid, {})
        if kind == "started" and not rec.get("started"):
            rec["started"] = True
            path = str(item.get("agentPath") or "")
            desc = rec.get("desc") or (path.split("/")[-1] if path else "") or "sub-agent"
            rec["desc"] = desc
            return [CommonEvent(type=SUBAGENT_START, data={
                "description": desc,
                "subagent_type": "general-purpose",
                # Background semantics — same contract as _handle_collab's
                # START (the badge clears on this agent's own SUBAGENT_END).
                "run_in_background": True,
                "tool_use_id": aid,
            })]
        if kind == "interrupted" and rec.get("started") and not rec.get("ended"):
            rec["ended"] = True
            self._resolved_subagents.add(aid)
            return [CommonEvent(type=SUBAGENT_END, data={"tool_use_id": aid})]
        return []

    def _on_turn_completed(self, turn: dict) -> list[CommonEvent]:
        # Sub-agents still active (pendingInit/running) at the MAIN turn's
        # completion are BACKGROUND sub-agents (spawned without wait_agent) — the
        # daemon keeps running them on their own threads past this turn. With a bg
        # supervisor (``supervised_bg`` — local layer) do NOT sweep them: the
        # session's per-thread supervisor emits each one's SUBAGENT_END on real
        # completion, so sweeping here would clear the badge prematurely; keep
        # still-active entries tracked (drop only resolved ones). Without one
        # (remote path) sweep them as before so a badge can't hang. Foreground
        # (waited) sub-agents are terminal by main-turn end either way (``ended``
        # set in _handle_collab), so they are never in the sweep. A reasoning item
        # still open (an interrupt) ends here, so the pump saves what streamed
        # instead of carrying it into the next turn.
        sweep: list[CommonEvent] = [
            CommonEvent(type=THINKING, data={"phase": "end", "text": ""})
            for _ in self._open_reasoning]
        self._open_reasoning.clear()
        self._reasoning_part.clear()
        self._note_items.clear()
        if self._supervised_bg:
            self._subagents = {
                aid: rec for aid, rec in self._subagents.items()
                if rec.get("started") and not rec.get("ended")
            }
        else:
            for aid, rec in self._subagents.items():
                if rec.get("started") and not rec.get("ended"):
                    self._resolved_subagents.add(aid)
                    sweep.append(CommonEvent(type=SUBAGENT_END, data={"tool_use_id": aid}))
            self._subagents = {}

        # Background terminals (unified_exec) still open at turn end have
        # definitely yielded — START any the mid-turn triggers missed. Runs on
        # every status (turn/interrupt does NOT kill background terminals).
        # Supervised (local + ≥0.5.18 remote): keep them tracked — the real
        # item/completed emits BG_COMMAND_END. Unsupervised (legacy remote
        # satellite): resolve to "completed" now — no idle delivery exists
        # there, so a held badge could never clear.
        for iid, rec in list(self._bg_commands.items()):
            if not rec["started"]:
                sweep.append(self._bg_command_start_event(iid, rec))
            if self._supervised_bg_commands:
                rec["swept"] = True
            else:
                if self._session_id:
                    get_bg_command_registry(self._session_id).mark_done(iid)
                sweep.append(CommonEvent(type=BG_COMMAND_END, data={
                    "tool_use_id": iid, "status": "completed"}))
                del self._bg_commands[iid]

        status = turn.get("status", "completed")
        if status == "failed":
            err = turn.get("error", {}) or {}
            return sweep + self.unpriced_cost() + [
                self._error_event(err, "Turn failed"), CommonEvent(type=DONE)]
        if status == "interrupted":
            # Abort path — the turn was interrupted; just close it out.
            return sweep + self.unpriced_cost() + [CommonEvent(type=DONE)]

        # Success: the reply's cost is every model call it made.
        meta = self._reply_cost()
        # Context gauge: Codex app-server reports the last call's prompt size +
        # the model context window, so (unlike exec mode) we CAN show it.
        meta["context_used"] = self._last_input if self._ctx_window else 0
        meta["context_max"] = int(self._ctx_window or 0)
        # Native wall-clock from the daemon (the layer also injects its own).
        if turn.get("durationMs") is not None:
            meta["duration_ms"] = int(turn["durationMs"])
        return sweep + [CommonEvent(type=METADATA, data=meta), CommonEvent(type=DONE)]

    def _reply_cost(self) -> dict:
        """The cost and the token columns of the reply's calls, each call
        priced on its own (``config.price_requests``: OpenAI's long-context
        tier, 2x input and 1.5x output past 272K, applies to a call whose own
        prompt passes it, never to a reply whose calls together do). The
        calls are then priced: a later ending of the same reply adds none."""
        requests, self._turn_requests = self._turn_requests, []
        cost = 0.0
        if self._model and requests:
            model, rates = self.turn_rates or (self._model, _model_rates(self._model))
            cost = app_config.price_requests(model, requests=requests, rates=rates)
        tokens = app_config.sum_requests(requests)
        return {
            "cost_usd": cost,
            "cost_is_delta": True,
            "input_tokens": tokens.input_tokens,
            "output_tokens": tokens.output_tokens,
            "cache_read": tokens.cache_read_tokens,
            "cache_write": tokens.cache_write_tokens,
        }

    def unpriced_cost(self) -> list[CommonEvent]:
        """The calls of a reply that ends any other way than complete (its
        engine's error, a Stop, an ending the platform writes): one METADATA
        marked ``cost_only``, which the pump counts in the reply's cost and
        tokens with no frame and no saved row. A saved metadata row reads as
        a reply its engine kept (``core.session.cut_turn``), and the chat
        would show it a cost line. [] when the reply made no call, or its
        calls are priced."""
        if not self._turn_requests:
            return []
        return [CommonEvent(type=METADATA, data={**self._reply_cost(), "cost_only": True})]

    def pending_bg_subagents(self) -> list[dict]:
        """Background sub-agents still active at main-turn end (started, not yet
        terminal). The session arms a supervisor per entry to await each one's
        real completion. Returns ``[{"agent_id", "description"}]`` — ``agent_id``
        is the sub-agent's thread id (also the SUBAGENT_START / live-badge key).
        """
        return [
            {"agent_id": aid, "description": rec.get("desc") or "sub-agent"}
            for aid, rec in self._subagents.items()
            if rec.get("started") and not rec.get("ended")
        ]

    def subagent_end_event(self, agent_id: str) -> list[CommonEvent]:
        """SUBAGENT_END for a background sub-agent whose supervisor saw it
        terminate. Idempotent: marks the agent ``ended`` so a later turn's stray
        collab snapshot can't re-open its badge. Returns [] if already ended.
        """
        if agent_id in self._resolved_subagents:
            return []
        rec = self._subagents.get(agent_id)
        if rec is not None:
            rec["ended"] = True
        self._resolved_subagents.add(agent_id)
        return [CommonEvent(type=SUBAGENT_END, data={"tool_use_id": agent_id})]

    def _bg_command_start_event(self, item_id: str, rec: dict) -> CommonEvent:
        """BG_COMMAND_START for one candidate: marks it started and registers
        the spawn so the pump/monitors gate on its completion. Payload mirrors
        the CLI's bg_command_start; ``tool_use_id`` is the itemId — the same key
        as the Bash card and BG_COMMAND_END. The registry task key is ALSO the
        itemId (not the unified_exec processId, which the approval-path
        item/started omits — it may never become known; when it does, it lives
        in the rec for backgroundTerminals/list matching only)."""
        rec["started"] = True
        if self._session_id:
            # Nudge label: bare command text — the itemId is an app-server
            # internal the model never sees, so it would only confuse it.
            get_bg_command_registry(self._session_id).register_spawn(
                item_id, item_id,
                label=shorten_label(rec.get("command", "")))
        return CommonEvent(type=BG_COMMAND_START, data={
            "tool_use_id": item_id,
            "command": rec.get("command", ""),
            "description": "background terminal",
        })

    def _start_open_bg_commands(self) -> list[CommonEvent]:
        """BG_COMMAND_START for every candidate not yet started — called when
        the stream proves the model yielded past them (text/reasoning delta)."""
        return [self._bg_command_start_event(iid, rec)
                for iid, rec in self._bg_commands.items() if not rec["started"]]

    def pending_bg_commands(self) -> list[dict]:
        """Background terminals started (badge live) but not yet ended. The
        session's drain reconciles these against thread/backgroundTerminals/
        list; _teardown_bg resolves them as killed (a fresh daemon knows
        nothing of old processIds)."""
        return [
            {"process_id": rec["process_id"], "item_id": iid,
             "command": rec.get("command", "")}
            for iid, rec in self._bg_commands.items() if rec["started"]
        ]

    def tracks_bg_command(self, params: dict) -> bool:
        """True when a notification's params carry a completion for a TRACKED
        background terminal — the router's cheap between-turns OOB gate."""
        item = (params.get("item") if isinstance(params, dict) else None) or {}
        return (item.get("type") == "commandExecution"
                and item.get("id") in self._bg_commands)

    async def read_turn_rates(self) -> None:
        """The price of the turn about to run, off the loop. ``turn/completed``
        is translated in the owner's sync loop, which cannot await, and a read
        there would hold the turn's ``DONE`` behind the lane. So a model set
        during the turn prices the next one, not the one that ran."""
        model = self._model
        self.turn_rates = (model, await run_db_fast(_model_rates, model)) if model else None

    def thread_id_metadata(self, thread_id: str) -> list[CommonEvent]:
        """Emit codex_thread_id once for DB persistence (called by the session)."""
        if thread_id and not self._emitted_thread_id:
            self._emitted_thread_id = True
            return [CommonEvent(type=METADATA, data={"codex_thread_id": thread_id})]
        return []

"""What a dashboard socket decides about a chat's session before it spawns or resumes
one: the role and the layer, interactive or headless, a model the layer serves, whose
folder holds the session file, whether the viewer may re-warm the chat, and the
spawn's outcome."""

import logging
from typing import NamedTuple

import psycopg

from auth.providers import acting_role_of
from core import execution_mode, placement
from core.config.task_config_builder import (
    resolve_task_identity,
    run_allows_knowledge_rw,
)
from core.execution_layer import ExecutionLayer
from core.session import session_kind, visibility as _vis
from core.session.session_manager import layer_for_chat
from storage import database as task_store

logger = logging.getLogger("otodock")


class _SpawnResult(NamedTuple):
    """Resolved session spawn outcome from ``_create_or_resume_session``.

    Returned regardless of ``adopt``. When ``adopt=False`` the connection's
    VIEWED attributes (``session_id``/``layer``/``session_execution_target``/
    ``session_fallback_reason``) are NOT written — the caller (a backgrounded
    warmup spawn) decides whether to adopt these, so a spawn for a chat the user
    has navigated away from never clobbers the now-viewed chat's state."""
    session_id: str
    layer: ExecutionLayer
    execution_target: str
    fallback_reason: str | None
    # True when this session was spawned as the native interactive TUI under a
    # PTY rather than headless ``-p``. The caller
    # attaches a PTY viewer + skips the server-kick when set.
    interactive: bool = False
    # True when the cold first prompt was delivered as the codex launch arg
    # (auto-runs) → the caller must NOT also type it into the PTY (would double).
    first_prompt_in_argv: bool = False


def _role_and_layer(
    user_sub: str, agent: str, chat: dict | None, fallback_user: dict | None = None,
) -> "tuple[str, ExecutionLayer]":
    """Role + the chat's execution layer (its stored path + pinned target) in
    ONE executor job: ``get_execution_layer`` reads remote_store and platform
    settings for a remote target, so the pair belongs off the loop together.
    The role is ``acting_role_of`` (the live row, or the connect-time dict a
    socket kept): a session's target must match the role it was built with."""
    role = acting_role_of(user_sub, agent, fallback_user=fallback_user)
    layer = layer_for_chat(agent, chat, user_sub=user_sub, role=role)
    return role, layer


def _resolve_session_interactive(agent_cfg, chat_exec_mode: str = "") -> bool:
    """The interactive resolution for a built AgentConfig.

    The global kill-switch + per-chat override / per-agent default, gated to a CLI
    layer and a supported target: Claude AND Codex can run
    interactive LOCAL or on a REMOTE satellite that advertises the
    ``interactive_pty`` capability (else -p); any other remote layer is -p.
    Single source of truth for BOTH the spawn gate (``_create_or_resume_session``)
    and the pre-warm skip (``_handle_pre_warmup``).

    Resolved step-by-step (same precedence + result as ``execution_mode.
    resolve_execution_mode``, then the path/target gates) so the log names the
    step that DECIDED: why a chat spawned headless must be readable in the
    logs.
    """
    _valid = (execution_mode.INTERACTIVE, execution_mode.HEADLESS)
    if chat_exec_mode in _valid:
        step, interactive = "chat-override", chat_exec_mode == execution_mode.INTERACTIVE
    elif (agent_cfg.default_execution_mode or "") in _valid:
        step, interactive = ("agent-default",
                             agent_cfg.default_execution_mode == execution_mode.INTERACTIVE)
    else:
        step, interactive = "platform-default", False
    # The kill-switch outranks both overrides but only ever forces -p, so the
    # settings read is needed only when the tentative answer is interactive.
    if interactive and not execution_mode.is_interactive_enabled():
        step, interactive = "kill-switch", False
    exec_path = agent_cfg.execution_path or ""
    exec_target = agent_cfg.execution_target or placement.LOCAL
    from core.session.session_manager import get_layer_capabilities as _caps
    _c = _caps(exec_path)
    if interactive and not (_c and _c.runtime.supports_interactive_pty):
        step, interactive = "path", False
    if interactive and not placement.is_local(exec_target):
        from core.remote.satellite_connection import get_connection_manager
        if not get_connection_manager().satellite_supports_pty(exec_target):
            step, interactive = "satellite-pty", False
    logger.info(
        "WS dashboard interactive resolution: %s (decided by %s) agent=%s "
        "path=%s target=%s",
        "interactive" if interactive else "-p", step,
        agent_cfg.agent_name, exec_path, exec_target,
    )
    return interactive


def _model_allowed_for_path(model: str, exec_path: str) -> bool:
    """True iff the execution layer serves this model (execution_layer_models —
    builtins + admin customs). A chat-switch race can deliver the PREVIOUS
    chat's model to this chat (the dashboard's selector fires model_change
    while the connection still points at the old chat) — a Claude model landing
    on a codex thread 400s every turn until the user flips the selector back,
    so a model foreign to the chat's layer must be refused, never applied.
    Empty model (agent/layer default) and unknown paths pass; a validation
    error passes too (this is a guard against cross-layer poison, not the
    model registry's gatekeeper)."""
    if not model or not exec_path:
        return True
    try:
        from storage.billing import subscription_store
        return any(
            (m.get("model_id") or "") == model
            for m in subscription_store.list_models(exec_path)
        )
    except psycopg.Error:
        return True


def _resume_username_for_chat(
    cid_for_resume: str, agent_for_resume: str, viewer_username: str,
) -> str:
    """The username whose persistent dir (``.claude``/``.codex``) holds this
    chat's session file, for ``can_resume_session``. A ``task-{run}`` chat
    wrote its JSONL/rollout in the TASK's scope dir (agent-scope → ``""``;
    user-scope → the creator), NOT the viewer's — mirrors the
    ``resolve_task_identity`` rebuild ``_create_or_resume_session`` uses. A
    Shared-only agent's HUMAN chats also mount the agent scope
    (``mount_username=""`` → the JSONL lives under ``workspace/.claude``).
    Without either branch the resume CHECK looks in the viewer's dir and always
    returns False → a fresh, context-less spawn even though the conversation is
    resumable on disk."""
    if session_kind.is_task_chat_id(cid_for_resume):
        trun = task_store.get_run(session_kind.run_id_of_chat(cid_for_resume))
        if trun:
            tident = resolve_task_identity(
                agent_for_resume, trun.get("scope") or "agent", trun.get("created_by"),
                allow_knowledge_rw=run_allows_knowledge_rw(trun.get("task_type")),
            )
            return tident.username or ""
    if _vis.is_shared_only(agent_for_resume):
        return ""
    # A chat the agent works in as itself lives in the agent's folder: a lane
    # a person's session wrote in their own folder starts again once, from
    # its written history.
    chat = task_store.get_chat(cid_for_resume) if cid_for_resume else None
    if chat and _vis.lane_scope(chat) is not None:
        return ""
    return viewer_username


class NotTheirsToStart(RuntimeError):
    """A turn of a person ``_rewarm_chat_allowed`` refuses would start a
    chat's dead session: it is never built as them under another's chat.
    The sentence names the person whose chat it is only on a person's own."""

    def __init__(self, chat: dict | None = None) -> None:
        if chat and _vis.is_synthetic_owner(chat.get("user_sub") or ""):
            super().__init__("This chat's session has ended, and you may not start it again.")
            return
        super().__init__("This chat's session has ended. Only the person whose chat it is "
                         "can start it again.")


def not_theirs_to_change(chat: dict | None) -> str:
    """The words of a door that closes ``chat``'s session and starts its next
    one, for a person ``_rewarm_chat_allowed`` refuses: the session may still
    run there, so they hold whether it runs or ended."""
    if chat and _vis.is_synthetic_owner(chat.get("user_sub") or ""):
        return "You may not do this in this chat."
    return "Only the person whose chat it is can do this."


def _rewarm_chat_allowed(
    chat: dict, cid: str, viewer_sub: str, user_agents: list[str], *, admin: bool = False,
) -> bool:
    """May this viewer re-warm EXISTING chat row ``chat`` (id ``cid``)?

    Own chats and a Shared-only agent's synthetic ``agent::`` chats (for
    whoever may use the agent: its assigned users, and a platform admin,
    ``admin``) reuse directly. A ``task-{run}`` chat is owned by the
    synthetic ``task::<agent>`` sub (agent-scope) or the creator
    (user-scope) — never the viewer — and the continue-gate
    (``_deny_task_continue``) already vetted the viewer at every warmup/chat
    entry point, so ownership is granted here. Without the task clause the
    warmup treats a task continue as a NEW chat: the stored session_id is
    never read, the resume gate is skipped, and a fresh context-less session
    silently overwrites the chat's session binding."""
    if chat["user_sub"] == viewer_sub:
        return True
    if session_kind.is_task_chat_id(cid):
        # The id shape alone — a run row is not required here because the
        # continue-gate (_deny_task_continue, which fails closed without a
        # run) runs BEFORE this at every warmup / chat entry point.
        return True
    return (
        _vis.is_shared_chat_owner(chat["user_sub"])
        and (admin or chat.get("agent", "") in user_agents)
    )

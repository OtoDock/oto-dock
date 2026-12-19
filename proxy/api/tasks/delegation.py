"""Delegation (Projects) API: the delegation session surface.

``POST /v1/delegation/spawn`` replaces the old MCP-side create→patch→run
dance with ONE atomic call: authorization (``services/delegation/spawn_authz``
— kill-switch, roster, scope clamp, identity, per-creator cap), worker-chat
creation for ``surface="chat"``, the dynamic-task row with its on-complete
callback registered BEFORE the fire, and the ``delegate_spawn`` badge event
on the delegating chat.

Beside the spawn: the visibility reads (``/v1/delegation/sessions``,
``…/peek``), ``send_files`` (``services/delegation/file_transfer``),
``attach_result_files`` (a delegated worker's deliverables,
``services/delegation/result_files``; the one route the kill-switch does not
gate) and ``adopt``.
"""

import asyncio
import functools
import json
import logging
import re
import uuid
from types import SimpleNamespace
from typing import Literal, cast

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from auth.providers import (
    UserContext,
    get_current_user,
    require_auth,
    require_user,
    work_cap,
)
from core import placement
from core.config import spender
from core.session import session_kind, turn_holder
from core.session.visibility import (
    SCOPE_AGENT,
    SCOPE_USER,
    chat_history_owner,
    drive_refusal_for,
    holds_place,
    is_phone_chat_owner,
    is_task_chat_owner,
    lane_round,
    lane_scope,
    nouser_read_targets,
    shared_chat_owner,
)
from services.delegation import file_transfer, lane_status, result_files
from services.delegation.spawn_authz import (
    authorize_spawn,
    cap_held,
    cap_key,
    check_delegation_chain,
    check_spawn_cap,
    validate_spawn_overrides,
)
from services.scheduler import lane_steer, lanes, scheduler, task_kinds
from services.scheduler.task_fields import Timeout as _Timeout
from storage import database as task_store
from storage.mcp import mcp_store
from ws import wire_events as wire

logger = logging.getLogger("otodock.delegation-api")
# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])

_PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# Server-owned callback template — the scheduler's delivery path substitutes
# the {{...}} tokens at terminal time (see _deliver_task_result).
_ON_COMPLETE_PROMPT = (
    "[BACKGROUND_TASK_RESULT]\n"
    "Task '{{task_name}}' (id: {{task_id}}, worker chat: {{chat_id}}) "
    "finished with status={{status}}.\n\n"
    "Output:\n{{report}}\n\n"
    "Review the result and respond to the user appropriately. If status is "
    "user_interrupted, the user stopped or redirected the worker and the "
    "worker has ALREADY served them directly in its own chat — this callback "
    "was deferred until that settled. The [User interjected] lines above are "
    "their instructions and the turns after them are the worker's replies; "
    "fold that into your plan instead of re-delegating or assuming the lane "
    "died.\n\n"
    "This result is the worker's report and is final for its run. Do not "
    "answer it with another delegation just to acknowledge, confirm or thank "
    "— delegate again (continue_id) only when the user asked for more work "
    "or the worker is blocked on something only you can supply. Otherwise "
    "report to the user and let them decide what happens next."
)


def _callback_prompt(full_trail: bool) -> str:
    """The lane's callback template: it brings the worker's report, or with
    ``full_trail`` every message. The choice rides the stored template, so
    the send reads it after a restart too."""
    return (_ON_COMPLETE_PROMPT.replace(lanes.REPORT_TOKEN, lanes.TRAIL_TOKEN) if full_trail
            else _ON_COMPLETE_PROMPT)


class SpawnDelegateRequest(BaseModel):
    name: str
    prompt: str
    surface: Literal["chat", "task"]
    # Required for a fresh delegation; optional on continue_id (the continued
    # worker's own agent is authoritative — a mismatching value is rejected).
    agent: str = ""
    source_agent: str | None = None
    # Multi-turn: a prior worker chat id, a task-run chat id, or a prior
    # delegate task id. The worker retains its chat AND its context.
    continue_id: str | None = None
    project_id: str | None = None
    scope: str = "user"
    timeout_seconds: _Timeout = 1800
    # Optional per-lane execution overrides — for task-specific needs only;
    # omitted = the worker inherits the agent's configured defaults exactly
    # as before. Validated against the agent's envelope (enabled layers,
    # layer's model registry). On continue_id `layer` and `mode` are IGNORED
    # (the existing worker keeps its configuration); `model` moves the
    # continued worker to that model (``_continue_model_change``).
    model: str | None = None
    layer: str | None = None
    mode: Literal["interactive", "non-interactive"] | None = None
    # Checks on the worker's runs: the target agent's offered
    # checks and the caller's own, by name; the agent's mandatory ones run
    # regardless. On continue_id the list replaces the worker chat's.
    checks: list[str] | None = None
    # The machine the worker's runs use (a name, an id, ``local`` or
    # ``default``): validated after the scope clamp for the delegating
    # person on the worker agent (``tasks.resolve_task_machine``). IGNORED on
    # continue_id: the continued worker's chat keeps its own machine.
    machine: str | None = None
    # The result brings every message of the worker's round, not its report
    # alone. A follow-up steered into a running round keeps that round's.
    full_trail: bool = False


def _resolve_continued_chat(continue_id: str) -> dict | None:
    """The chat row a continue_id points at.

    Accepts a worker chat id (surface="chat"), a task-run chat id
    (``task-run-…``), or a delegate task id (``dyn-…`` — resolved through its
    last completed run's session, since delegate task rows auto-clean after
    success). Every continuation flows through the chat row so the new run
    appends to the SAME chat and runs on the SAME agent.
    """
    row = task_store.get_chat(continue_id)
    if row:
        return row
    session_id = task_store.get_task_session(continue_id)
    if session_id:
        return task_store.get_chat_by_session(session_id)
    return None


def _model_served_by_layer(model: str, layer: str) -> bool:
    """True iff the execution layer serves this model. Fail-OPEN on lookup
    errors — this guards cross-layer poison, it is not the registry's
    gatekeeper (twin of ws/dashboard._model_allowed_for_path)."""
    try:
        from storage.billing import subscription_store
        return any(
            (m.get("model_id") or "") == model
            for m in subscription_store.list_models(layer)
        )
    except (ImportError, psycopg.Error):
        return True


def _model_is_cross_layer_poison(model: str, layer: str) -> bool:
    """POSITIVE cross-layer evidence only: the model is NOT served by
    ``layer`` but IS served by some other layer (the 2026-08 stamp bug shape
    — a Claude model on a codex lane). A model unknown to the registry
    everywhere is NOT poison (custom/retired ids keep their pin; spawn
    validation owns that case). Fail-open (False) on lookup errors."""
    try:
        if _model_served_by_layer(model, layer):
            return False
        from storage.billing import subscription_store
        return any(
            (m.get("model_id") or "") == model
            and (m.get("layer") or "") != layer
            for m in subscription_store.list_models()
        )
    except (ImportError, psycopg.Error):
        return False


#: Why a continue names a chat the caller may not continue.
CONTINUE_NOT_YOURS = ("That chat is not a worker of this chat or one of your own "
                      "chats, so it cannot be continued.")
#: Why a lane is not continued at another scope than its first round's: it
#: keeps that scope for good (``visibility.lane_round``).
LANE_WORKS_AS_AGENT = "This chat works as the agent. Continue it at that scope, or start a new chat."
LANE_WORKS_AS_PERSON = ("This chat works as the person who started it. Continue it at that scope, "
                        "or start a new chat.")
#: Why a task may not continue a session.
SESSION_NOT_CONTINUED = ("That session is not a task run's session or a worker you "
                         "may continue.")


def continue_refusal(u: UserContext, chat: dict, parent_chat_id: str, owner: str) -> str:
    """Why the caller may not continue ``chat``, "" when it may: a worker of
    the caller's own chat (``parent_chat_id``) or a chat in the caller's own
    history pool (``owner``), never an arbitrary chat id, and only one the
    caller may drive (``drive_refusal_for``). A caller with no chat (a
    cookie, the master key) has no workers: its empty parent would match
    every chat that is nobody's worker. Reads the store: off the loop."""
    is_worker = bool(parent_chat_id) and chat.get("parent_chat_id") == parent_chat_id
    if not is_worker and chat.get("user_sub") != owner:
        return CONTINUE_NOT_YOURS
    return drive_refusal_for(u, chat)


def session_continue_refusal(u: UserContext, agent: str, session_id: str) -> str:
    """Why a task of ``agent`` may not continue ``session_id``, "" when it
    may: every chat that names the session is a task run's or a delegated
    worker's of that agent (``runner.continued_chats``, the half the fire
    asks again), and the caller may continue the newest of them by the rule
    a ``delegate(continue_id=)`` asks (``continue_refusal``). A session no
    chat names, or one a person's own chat names, is refused. A value that
    is no session id starts a new session and continues nothing.
    Synchronous: the DB executor."""
    from services.scheduler.runner import _is_valid_session_uuid, continued_chats
    if not _is_valid_session_uuid(session_id):
        return ""
    chats = continued_chats(agent, session_id)
    if not chats:
        return SESSION_NOT_CONTINUED
    caller = task_store.get_chat_by_session(u.session_id) if u.session_id else None
    owner = (shared_chat_owner(agent) if u.acting_sub is None
             else chat_history_owner(agent, u.acting_sub))
    return continue_refusal(u, chats[0], (caller or {}).get("id") or "", owner)


async def _worker_mid_turn(chat_id: str) -> bool:
    """The steer's own signals (``lane_steer.try_steer_continue``) that the
    worker is working: a live pump on its chat (a task round or a person's
    turn), on a shared chat a turn in any state (``lanes.judged_turn``, the
    one answer the lane gates read), or a RUNNING run on it (the spawn
    window before the pump, the delivery phase after it)."""
    from storage.automation import run_status
    if await lanes.lane_busy(chat_id):
        return True
    return bool(await asyncio.to_thread(
        task_store.list_runs, limit=1, chat_id=chat_id, status=run_status.RUNNING))


async def _follow_up_waits(chat: dict) -> bool:
    """A follow-up to a working lane: its run waits behind the lane's work at
    the lane gate (``lanes._settle_prior_lane``: the lane's turn, its earlier
    rounds one after another, a report it still owes). Working: a turn on
    the chat (``_worker_mid_turn``), a live run of the lane's own
    (``_run_holds_place``), or a report the lane still owes
    (``lanes.report_pending``)."""
    chat_id = chat.get("id") or ""
    if lanes.report_pending(chat_id, chat.get("session_id") or ""):
        return True
    if await _worker_mid_turn(chat_id):
        return True
    return await _run_holds_place(chat)


async def _run_holds_place(chat: dict) -> bool:
    """A live delegate run of the lane, pump or not (waiting for its slot,
    starting, ending): the cap counts it, so a follow-up that waits behind it
    adds no parallel worker. Behind a report still owed or a turn of no run,
    the follow-up's own run is the lane's one and counts."""
    return bool(await asyncio.to_thread(
        task_store.live_delegate_run_ids_for_chat, chat.get("id") or ""))


async def _round_drives_live_terminal(chat_id: str, continue_session: str | None) -> bool:
    """The runner's predicate (the round's first step,
    ``TaskRun._open_round``): a continue round on a resumable session
    drives the chat's live interactive terminal instead of spawning — the
    terminal keeps the model it runs."""
    from services.scheduler import interactive
    from services.scheduler.runner import _is_valid_session_uuid
    return (_is_valid_session_uuid(continue_session)
            and (await interactive.lane_terminal(chat_id)).terminal is not None)


def _provider_change_blocker(chat: dict, layer: str, model: str) -> str:
    """The dashboard's rule for an engine that pins its model provider for
    the life of a chat (Codex: ``model_provider`` in config.toml, kept by the
    thread): a continue cannot move the worker to another provider's model."""
    from core.session.session_manager import get_layer_capabilities
    caps = get_layer_capabilities(layer)
    if caps is None or not caps.behaviour.provider_pinned_per_session:
        return ""
    current = chat.get("model") or ""
    if not current:
        return ""
    import config as app_config
    if app_config.get_model_provider(model, layer=layer) == app_config.get_model_provider(current, layer=layer):
        return ""
    return (f"{caps.display_name} keeps its model provider for the life of a chat: this "
            f"worker runs {current} and {model} needs another provider. Delegate a new "
            "worker to use it.")


def _asked_model(chat: dict, model: str | None) -> str:
    """The model ``delegate(continue_id=…, model=…)`` names, as it runs
    today on the worker's engine (``config.live_model_id``), so a retired
    id whose successor the worker runs asks no change. The chat's own
    model as written asks none either."""
    if not model or model == (chat.get("model") or ""):
        return model or ""
    import config as app_config
    return app_config.live_model_id(model, chat.get("execution_path") or "")


async def _continue_model_change(
    chat: dict, model: str | None, continue_session: str | None,
) -> str:
    """Apply ``delegate(continue_id=…, model=…)`` to the continued worker.

    '' when there is nothing to change (no model, or the chat's current
    one). Otherwise the model is validated against the chat's layer (the
    cross-layer rule of the continue re-derivation), refused while the worker
    works (``_follow_up_waits``: a steer cannot change a model, and a round
    queued ahead would run on the old one) or when the round would drive a
    live terminal, then persisted on the chat row — the round's billing
    and the dashboard header read it — and announced to a viewer of the chat
    the way the dashboard's own model switch is. Returns the model the round
    respawns the worker on (``TaskDefinition.respawn_for_model``), as the
    validator answers it."""
    if not model or model == (chat.get("model") or ""):
        return ""
    chat_id = chat["id"]
    from core.session.session_manager import resolve_execution_path
    layer = await asyncio.to_thread(
        resolve_execution_path, chat.get("agent") or "", chat.get("execution_path") or "",
    )
    # The fresh spawn's rule: a model the worker's layer serves and the
    # admin left enabled.
    from services.delegation.spawn_authz import validate_spawn_overrides
    model = await asyncio.to_thread(validate_spawn_overrides, chat.get("agent") or "", layer, model)
    blocker = await asyncio.to_thread(_provider_change_blocker, chat, layer, model)
    if blocker:
        raise HTTPException(400, blocker)
    if await _follow_up_waits(chat):
        # A turn, a follow-up that waits, a report it owes: a round queued
        # ahead of this one would run on the old model.
        raise HTTPException(
            409,
            "The worker is still working, and its model cannot change while it "
            "works. Wait for the worker's result, then continue with the "
            "model; or continue without a model to send this follow-up now.",
        )
    if await _round_drives_live_terminal(chat_id, continue_session):
        raise HTTPException(409, lanes.MODEL_TERMINAL_OPEN)
    from core.events import chat_writer
    await chat_writer.submit(
        chat_id, functools.partial(task_store.update_chat, chat_id, model=model),
        label="delegate_model",
    )
    from core.session.session_state import broadcast_chat_frame
    broadcast_chat_frame(chat_id, {
        "type": wire.MODEL_CHANGED, "model": model, "chat_id": chat_id,
    })
    logger.info(
        "Delegated continue moves worker chat %s to model=%s "
        "(was %s): the round respawns it",
        chat_id[:8], model, chat.get('model') or '-'
    )
    return model


def _continue_machine(chat: dict, agent: str, scope: str,
                      created_by: str | None) -> tuple[str, str]:
    """Where a continue of a chat runs, as ``(machine, refusal)``: where its
    session lives, for the round's own run person and guard
    (``task_config_builder.continue_place``). The round reads it again when
    it starts. Synchronous: the DB executor."""
    from core.config import task_config_builder as tcb
    identity = tcb.resolve_task_identity(agent, scope, created_by)
    owner = tcb.worker_machine_owner(SimpleNamespace(
        task_type=task_kinds.DELEGATE, target_chat_id=chat.get("id") or "",
        created_by=created_by, agent=agent))
    place, refusal = tcb.continue_place(chat, identity, owner, agent=agent)
    return ("" if refusal else place), refusal


@router.post("/v1/delegation/spawn")
async def spawn_delegate(
    req: SpawnDelegateRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    u = require_auth(user)
    # A continuation derives its agent from the continued worker itself — the
    # caller may omit `agent`, and a mismatching value is rejected instead of
    # silently running the continuation on the wrong agent (a --resume under
    # another agent's config dir never finds the conversation: the CLI answers
    # "No conversation found with session ID: …" and that becomes the output).
    continued_chat: dict | None = None
    if req.continue_id:
        continued_chat = await asyncio.to_thread(
            _resolve_continued_chat, req.continue_id,
        )
        if not continued_chat:
            raise HTTPException(
                404,
                f"No worker chat or delegate task '{req.continue_id}' to continue.",
            )
        if req.agent and req.agent != continued_chat.get("agent"):
            raise HTTPException(
                400,
                f"continue_id '{req.continue_id}' belongs to agent "
                f"'{continued_chat.get('agent')}' — omit `agent` on continues "
                "or pass that exact value.",
            )
    effective_agent = (continued_chat or {}).get("agent") or req.agent
    if not effective_agent:
        raise HTTPException(400, "agent is required for a fresh delegation.")
    # The cap counts in ``authorize_spawn`` and the run row lands in
    # ``trigger_task_now``: one spawn of a creator at a time between the two.
    async with cap_held(cap_key(u, target_agent=effective_agent, source_agent=req.source_agent,
                                x_agent_name=x_agent_name)):
        return await _spawn(req, u, x_agent_name, continued_chat, effective_agent)


async def _spawn(req: SpawnDelegateRequest, u: UserContext, x_agent_name: str | None,
                 continued_chat: dict | None, effective_agent: str) -> dict:
    """``spawn_delegate`` under its creator's cap."""
    authz = await asyncio.to_thread(
        lambda: authorize_spawn(
            u,
            target_agent=effective_agent,
            requested_scope=req.scope,
            source_agent=req.source_agent,
            surface=req.surface,
            x_agent_name=x_agent_name,
            continuing=continued_chat is not None,
        )
    )

    # Who the round spends (``core/config/spender.py``), recorded on its row:
    # the token's own person, else what the delegating session passes on.
    # Never the request's words, never an agent's slug.
    chat_lane = (not session_kind.is_task_chat_id(continued_chat.get("id"))
                 if continued_chat is not None else req.surface == "chat")
    if continued_chat is not None and chat_lane:
        # The one answer to whether the chat works as the agent (``lane_scope``,
        # which also asks the agent's modes): a lane whose agent no longer
        # offers its scope works as a person, as it builds.
        first = await asyncio.to_thread(lane_round, continued_chat.get("id") or "")
        works = SCOPE_AGENT if await asyncio.to_thread(lane_scope, continued_chat) else SCOPE_USER
        if first is not None and works != authz.scope:
            raise HTTPException(409, LANE_WORKS_AS_AGENT if works == SCOPE_AGENT else LANE_WORKS_AS_PERSON)
    payer = await asyncio.to_thread(functools.partial(
        spender.lane_spender, authz.acting_sub, u.session_id or "", authz.source_agent,
        agent=effective_agent, scope=authz.scope, chat_lane=chat_lane))
    if payer.refused:
        raise HTTPException(409, payer.refused)

    project_id = (req.project_id or "").strip()
    if project_id and not _PROJECT_ID_RE.match(project_id):
        raise HTTPException(
            400,
            "project_id must be a short slug: lowercase letters, digits, "
            "'-' or '_' (max 64 chars).",
        )

    # Per-lane execution overrides: continue keeps the existing worker's
    # configuration (fresh spawns validate against the agent's envelope and
    # store the model the validator answers, a retired id as it runs today);
    # only its model may move, below.
    respawn_for_model = False
    ov_model, ov_layer, ov_mode = (
        (None, None, None) if req.continue_id
        else (req.model, req.layer, req.mode)
    )
    if ov_model or ov_layer:
        ov_model = await asyncio.to_thread(
            functools.partial(validate_spawn_overrides, effective_agent, ov_layer, ov_model,
                              user_sub=payer.sub or ""),
        ) or None
    from api.tasks.tasks import _validate_checks, resolve_task_machine, task_audience
    # The worker's machine, after the clamp: the run person is the
    # delegating person for a user-scope worker, nobody for an agent-scope
    # one; a chat-surface worker may also name the delegating person's own
    # computer (it runs there as the agent). A continue keeps the worker's
    # computer for its owner only (below).
    worker_machine = "" if req.continue_id else await resolve_task_machine(
        u, effective_agent, req.machine, scope=authz.scope, created_by=authz.created_by,
        engine_path=ov_layer or "", chat_worker=req.surface == "chat")
    checks = await _validate_checks(effective_agent, req.checks, u)

    # Callback anchors come from the caller's OWN session token (the
    # delegating session). A cookie / master-key caller has no session —
    # the worker still runs, results live in its chat / run history.
    parent_session_id = u.session_id or ""
    parent_chat = None
    if parent_session_id:
        parent_chat = await asyncio.to_thread(
            task_store.get_chat_by_session, parent_session_id,
        )
    parent_chat_id = parent_chat["id"] if parent_chat else ""
    # Who typed the turn that delegates: the run's start reads their own
    # usage limit too, and a chat lane is attended only when its person typed
    # it (``task_config_builder.attended_chat_worker``).
    typist = turn_holder.typist(parent_chat_id, parent_session_id)
    attended = chat_lane and bool(authz.acting_sub) and typist == authz.acting_sub

    # Chain guard (fresh spawns only): cycles and over-deep chains 403 with a
    # message telling the agent what to do instead. Continues extend a lane
    # that already passed this at spawn time. Introduced with the symmetric
    # department topology (2026-09-02) — see spawn_authz.check_delegation_chain.
    if continued_chat is None:
        await asyncio.to_thread(
            check_delegation_chain,
            parent_chat_id, authz.source_agent, effective_agent,
        )

    # Resolve the worker chat / continuation session. Continues run inside
    # the continued chat regardless of surface — a continued task-run chat
    # behaves exactly like a worker chat (same chat, same agent, same pins).
    continue_session: str | None = None
    worker_chat_id = ""
    if continued_chat is not None:
        # Continuation authority (``continue_refusal``): a worker of THIS
        # chat or a chat in the caller's own history pool, which the caller
        # may drive (a run that writes the agent's knowledge is a manager's).
        refusal = await asyncio.to_thread(
            continue_refusal, u, continued_chat, parent_chat_id, authz.chat_owner)
        if refusal:
            raise HTTPException(403, refusal)
        worker_chat_id = continued_chat["id"]
        # A worker running on another person's computer is theirs to drive:
        # nobody else continues or steers it while its session lives there.
        from services.remote import chat_move
        lock = await asyncio.to_thread(chat_move.lock_sentence, continued_chat, u.acting_sub or "")
        if lock:
            raise HTTPException(409, lock)
        moving = chat_move.moving_sentence(worker_chat_id)
        if moving:
            raise HTTPException(409, f"{moving} Continue it when the move ends.")
        worker_machine, place_refusal = await asyncio.to_thread(
            _continue_machine, continued_chat, effective_agent, authz.scope, authz.created_by)
        # The parallel cap counts a continue that starts work: one on an idle
        # worker, one that moves the worker to another model (that only
        # happens on an idle worker, and respawns it), and one behind a
        # report still owed or a turn of no run. A follow-up behind a live
        # run of the lane never counts, unless that run ended before the
        # follow-up's run was queued (read again below). Before any write.
        asked_model = await asyncio.to_thread(_asked_model, continued_chat, req.model)
        asks_model_change = bool(asked_model) and asked_model != (continued_chat.get("model") or "")
        follow_up = not asks_model_change and await _follow_up_waits(continued_chat)
        held_place = follow_up and await _run_holds_place(continued_chat)
        if place_refusal and not follow_up:
            raise HTTPException(409, place_refusal)
        if not held_place:
            await asyncio.to_thread(check_spawn_cap, authz.created_by)
        # The chat's CURRENT session — re-read here, not a stale anchor.
        continue_session = continued_chat.get("session_id") or None
        # The existing worker keeps its configuration: re-derive the
        # per-lane overrides from the chat row's pins so a continued
        # lane can't flip to agent defaults changed since the spawn.
        # An empty mode pin is indistinguishable from "default" — only
        # an explicit pin re-pins.
        ov_model = continued_chat.get("model") or None
        ov_layer = continued_chat.get("execution_path") or None
        # Lenient re-derivation: a pre-fix lane whose chat row was stamped
        # with a model belonging to a DIFFERENT layer (the 2026-08
        # cross-engine poison) must keep continuing — drop the model pin
        # instead of converting the bad stamp into an explicit override
        # that the create-time validation would reject. Positive evidence
        # only: a registry-unknown model keeps its pin.
        if ov_model and ov_layer and _model_is_cross_layer_poison(ov_model, ov_layer):
            ov_model = None
        ov_mode = (continued_chat.get("execution_mode")
                   if continued_chat.get("execution_mode") in
                   ("interactive", "non-interactive") else None)
        # A model on the continue moves the worker to it: refused (4xx)
        # while it works — BEFORE the steer below, which cannot change a
        # model — or when the round would drive a live terminal; the round
        # then respawns the worker on it.
        moved_to = await _continue_model_change(
            continued_chat, asked_model, continue_session,
        )
        respawn_for_model = bool(moved_to)
        if moved_to:
            ov_model = moved_to
        # A lane that is WORKING on this caller's run takes the follow-up
        # into its live turn (the engine reads it at its next tool boundary,
        # nothing is interrupted) — no second run, the running run's report
        # covers it. Any refusal queues a run behind the lane, as before.
        steered = None if respawn_for_model else await lane_steer.try_steer_continue(
            continued_chat, req.prompt,
            parent_chat_id=parent_chat_id, source_agent=authz.source_agent,
            created_by=authz.created_by, cap=work_cap(u, effective_agent),
        )
        if steered is not None:
            logger.info(
                "Delegated follow-up steered: run=%s "
                "agent=%s by=%s "
                "worker_chat=%s continued=%s",
                steered['run_id'], effective_agent, authz.created_by, worker_chat_id,
                req.continue_id
            )
            return {**steered, "scope": authz.scope, "scope_note": None,
                    "project_id": project_id or None}
        if place_refusal:
            # Only a new round goes where its chat's session is.
            raise HTTPException(409, place_refusal)
        if held_place and not await _run_holds_place(continued_chat):
            await asyncio.to_thread(
                functools.partial(check_spawn_cap, authz.created_by, follow_up=True))
    elif req.surface == "chat":
        worker_chat_id = str(uuid.uuid4())
        # The run's own rule (the runner's ``_task_engine_and_model``: the
        # lane's pins, else the engine of the person whose accounts the lane
        # spends on the worker agent, as their own chat there takes, else
        # the agent's default), so the row the header and billing read
        # names the engine and model the run spawns on; the row's layer/mode
        # seed the continue re-derivation above.
        try:
            from services.scheduler.runner import _task_engine_and_model
            worker_layer, worker_model = await asyncio.to_thread(functools.partial(
                _task_engine_and_model,
                SimpleNamespace(agent=effective_agent, scope=authz.scope,
                                created_by=authz.created_by,
                                override_execution_path=ov_layer or None,
                                override_model=ov_model or None),
                payer=payer))
        except (RuntimeError, psycopg.Error):
            worker_layer, worker_model = ov_layer or "", ov_model or ""
        # A person with no account for that engine is told now, before any
        # row: their own chat there would not start either.
        from core.session.session_manager import resolve_execution_path
        lane_layer = await asyncio.to_thread(resolve_execution_path, effective_agent, worker_layer)
        refused = await asyncio.to_thread(functools.partial(
            spender.refusal, payer, lane_layer, agent=effective_agent, lane=True))
        if refused:
            raise HTTPException(409, refused)
        worker_row = await asyncio.to_thread(
            task_store.create_chat,
            worker_chat_id, authz.chat_owner, effective_agent, "auto",
            model=worker_model, origin="delegated",
            execution_path=worker_layer, execution_mode=ov_mode or "",
            parent_chat_id=parent_chat_id, project_id=project_id,
            delegate_role="worker", title=req.name,
        )
        if worker_machine and not placement.is_local(worker_machine):
            # The chat sits where its work was named to run from the start:
            # a first round that finds the computer offline leaves the chat
            # there, and its owner's continue goes back to it.
            await asyncio.to_thread(
                task_store.update_chat, worker_chat_id, execution_target=worker_machine)
            worker_row = {**worker_row, "execution_target": worker_machine}
        from services.apps import catalog
        catalog.announce_new_chat(worker_row)

    # The delegating chat is an orchestrator from its first delegation —
    # project or not (the dock and the sidebar accent key on the role).
    # project_id only rides along when one was passed: an unconditional
    # update would wipe an existing project linkage.
    if parent_chat_id:
        orchestrator_stamp: dict = {"delegate_role": "orchestrator"}
        if project_id:
            orchestrator_stamp["project_id"] = project_id
        await asyncio.to_thread(
            task_store.update_chat, parent_chat_id, **orchestrator_stamp,
        )
        _broadcast_orchestrator_stamp(
            cast("dict", parent_chat), project_id or cast("dict", parent_chat).get("project_id") or "",
        )

    # The task row. Delegates always run with notification_mode="none" — the
    # result returns via the on-complete callback; a separate "Task Complete"
    # notification would be redundant noise.
    task_id = f"dyn-{uuid.uuid4().hex[:8]}"
    has_callback = bool(parent_session_id)
    callback_prompt = _callback_prompt(req.full_trail)
    task = scheduler.TaskDefinition(
        id=task_id,
        name=req.name,
        agent=effective_agent,
        role_cap=work_cap(u, effective_agent),
        prompt=req.prompt,
        timeout_seconds=req.timeout_seconds,
        created_by=authz.created_by,
        scope=authz.scope,
        on_complete_agent=authz.source_agent if has_callback else None,
        on_complete_prompt=callback_prompt if has_callback else None,
        on_complete_session_id=parent_session_id or None,
        continue_session=continue_session,
        use_persistent=True,
        notification_mode="none",
        # Explicit marker — run classification, the spawn cap, and the
        # runs-listing split all key on it (no use_persistent derivation).
        # Auto-cleanup after the run still applies (keys on schedule/trigger).
        task_type=task_kinds.DELEGATE,
        target_chat_id=worker_chat_id or None,
        parent_chat_id=parent_chat_id or None,
        project_id=project_id or None,
        override_model=ov_model,
        override_execution_path=ov_layer,
        override_execution_mode=ov_mode,
        respawn_for_model=respawn_for_model,
        target_machine=worker_machine,
        # A chat lane's person, "" for the shared subscriptions; a task
        # lane's creator answers by the task rule.
        spender_sub=(payer.sub or "") if chat_lane else None,
        checks=checks,
        # A worker a task run delegates tells who that run tells.
        notify_audience=await task_audience(u, None),
        typist=typist or None,
    )
    await scheduler.add_dynamic_task(task, attended_by_turn=attended)
    # The persistent callback anchor (survives browser close / proxy restart)
    # rides the row, not the TaskDefinition — registered BEFORE the fire.
    if has_callback:
        await asyncio.to_thread(
            task_store.update_dynamic_task_on_complete,
            task_id, authz.source_agent, callback_prompt,
            parent_session_id, parent_chat_id or None,
        )

    run_id = await scheduler.trigger_task_now(
        task, trigger_type=task_kinds.TRIGGER_MANUAL, trigger_source=authz.source_agent,
    )

    # Delegate badge on the delegating chat — emitted by the PROXY once the
    # worker actually exists, keyed by the stable task_id (a rejected
    # delegation never strands a badge). Live pump when streaming (the normal
    # case — the delegating turn is still open), event-row fallback otherwise.
    if parent_chat_id:
        from core.events.common_events import DELEGATE_SPAWN, CommonEvent
        from core.session.session_state import inject_pump_event
        spawn_data = {
            # "type" rides along so the event-row fallback below persists the
            # same shape the pump stores (the dashboard's history reload keys
            # blocks on event_data["type"], not the event_type column).
            "type": wire.DELEGATE_SPAWN,
            "task_id": task_id,
            "task_name": req.name,
            "agent": effective_agent,
            "surface": req.surface,
            "chat_id": worker_chat_id or None,
            "prompt_preview": (req.prompt or "")[:100],
            "prompt": req.prompt or "",
        }
        if not inject_pump_event(
            parent_chat_id, CommonEvent(type=DELEGATE_SPAWN, data=spawn_data),
        ):
            await asyncio.to_thread(
                task_store.add_chat_message, parent_chat_id, "event", "",
                event_type=wire.DELEGATE_SPAWN, event_data=json.dumps(spawn_data),
            )

    logger.info(
        "Delegated: task=%s run=%s surface=%s "
        "agent=%s scope=%s by=%s "
        "worker_chat=%s project=%s "
        "continued=%s",
        task_id, run_id, req.surface, effective_agent, authz.scope, authz.created_by,
        worker_chat_id or '-', project_id or '-', req.continue_id or '-'
    )
    return {
        "task_id": task_id,
        "run_id": run_id,
        "chat_id": worker_chat_id or None,
        "agent": effective_agent,
        "scope": authz.scope,
        "scope_note": authz.scope_note or None,
        "project_id": project_id or None,
    }


def _broadcast_orchestrator_stamp(chat: dict, project_id: str) -> None:
    """Live ``chat_meta`` frame for an orchestrator stamp — the sidebar accent
    and the Dock gate key on delegate_role/project_id from the chats list,
    which otherwise refreshes only on its 30s poll / turn-end refetch.
    ``chat`` is the row the caller holds: its owner and agent name the
    catalog's audience, so no row is read here."""
    from core.session.session_state import broadcast_chat_frame
    chat_id = chat["id"]
    broadcast_chat_frame(chat_id, {
        "type": wire.CHAT_META,
        "chat_id": chat_id,
        "delegate_role": "orchestrator",
        "project_id": project_id,
    })
    # The catalog's ``sessions`` feed sees the stamp on every screen of the
    # chat's users, not only the socket viewing the chat.
    try:
        from services.apps import catalog
        catalog.chat_meta_changed(
            chat_id, {"delegate_role": "orchestrator", "project_id": project_id},
            owner=chat.get("user_sub") or "", agent=chat.get("agent") or "",
        )
    except (ImportError, psycopg.Error):
        logger.debug("catalog sessions delta (stamp) failed", exc_info=True)


class SendFilesRequest(BaseModel):
    target_agent: str
    paths: list[str]
    dest_dir: str = ""
    note: str = ""
    source_agent: str | None = None
    scope: str = "user"


@router.post("/v1/delegation/send_files")
async def send_files(
    req: SendFilesRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Copy workspace files into another agent's ``workspace/inbox/<source>/``.

    The proxy mediates (sandboxes cannot see each other); the roster edge
    is the consent — gates mirror ``spawn_authz`` via
    ``services/delegation/file_transfer``. Passive by design: no turn is
    spawned on the target and there is no active notice — its sessions
    see ``workspace/inbox/<source>/…`` in their workspace listing, and
    context travels IN the files (README pattern, taught by the skill).

    A session executing on a remote machine has its sources read through
    from the satellite first (``prefetch_remote_sources``): the workspace
    syncs at turn boundaries, so without it a file written this turn 404s
    and a file modified this turn ships stale bytes. When a path is still
    missing afterwards the 404 names the machine that could not provide it
    — the tool result must never read as "the tool is broken"."""
    u = require_auth(user)
    if not req.paths:
        raise HTTPException(400, "`paths` must name at least one file or directory.")
    authz = await asyncio.to_thread(
        lambda: file_transfer.authorize_send_files(
            u,
            target_agent=req.target_agent,
            requested_scope=req.scope,
            source_agent=req.source_agent,
            x_agent_name=x_agent_name,
        )
    )
    unavailable: list[str] = []
    held: list[str] = []
    if u.session_id:
        unavailable = await file_transfer.prefetch_remote_sources(
            u.session_id, authz, req.paths, held=held,
        )
    try:
        result = await asyncio.to_thread(
            lambda: file_transfer.perform_send_files(
                authz, paths=req.paths, dest_dir=req.dest_dir, note=req.note,
            )
        )
    except file_transfer.MissingSourcePath as e:
        if e.raw not in unavailable:
            raise
        if e.raw in held:
            raise HTTPException(
                status_code=404,
                detail=f"'{e.raw}' is not in the platform copy of your workspace, and "
                       "this session may not copy files from its machine into that "
                       "folder (its role cannot write there), so it cannot be sent",
            ) from None
        machine = await file_transfer.remote_source_label(u.session_id)
        raise HTTPException(
            status_code=404,
            detail=f"'{e.raw}' is not in the platform copy of your workspace "
                   f"and the remote machine {machine} could not provide it "
                   "(offline, or the file does not exist there)",
        ) from None
    file_transfer.schedule_inbox_fanout(
        authz.target_agent, result.landed, origin_user_sub=authz.owner_sub,
    )
    return {
        "transfer_id": result.transfer_id,
        "target_agent": authz.target_agent,
        "files": result.landed,
        "total_bytes": result.total_bytes,
        "scope": authz.dest_scope,
        "scope_note": authz.scope_note or None,
        "skipped": result.skipped,
    }


class AttachResultFilesRequest(BaseModel):
    paths: list[str]
    dest_dir: str = ""


@router.post("/v1/delegation/attach_result_files")
async def attach_result_files(
    req: AttachResultFilesRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """A delegated worker attaches deliverables to its result
    (``services/delegation/result_files``).

    The caller is resolved from its session token alone: the RUNNING
    delegate run of that session on the token's agent, and the run's
    dynamic task row name the delegating agent and chat. The destination is
    the delegating chat's workspace by the delivery's own who-wakes rule,
    never anything the worker sent; the files land under
    ``inbox/<worker agent>/`` (never overwriting), one row per file is
    recorded on the run, and the result names the rows when it is handed
    back. A session with no such run (a plain chat, a scheduled task, a turn
    after the run ended) gets one sentence and no copy. The kill-switch is
    not consulted: a running worker's result reports regardless."""
    u = require_auth(user)
    if not req.paths:
        raise HTTPException(400, "`paths` must name at least one file or directory.")
    if not u.session_id or not u.agent:
        raise HTTPException(400, "Only a delegated worker's session can attach result files.")
    # The cheap refusals before any run lookup or satellite read.
    if req.dest_dir and (err := file_transfer.validate_rel_dir(req.dest_dir)):
        raise HTTPException(400, f"Invalid dest_dir '{req.dest_dir}': {err}")
    if len(req.paths) > (cap := result_files.max_per_call()):
        raise HTTPException(413, f"Too many files ({len(req.paths)}, max {cap} per call): "
                                 "split the attach or send an archive.")
    from storage.pg import run_db
    try:
        run, task_row = await run_db(result_files.resolve_run, u.session_id, u.agent)
        authz = await result_files.authorize(run, task_row, u.session_id)
    except result_files.AttachRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    try:
        async with result_files.run_lock(authz.run_id):
            await run_db(result_files.check_run_cap, authz.run_id, req.paths)
            # The worker's current bytes, read through from its machine while
            # the session is live (the send_files rule); a path neither side
            # has is reported with the machine's name.
            unavailable = await file_transfer.prefetch_remote_sources(
                u.session_id, authz.as_send_files_authz(), req.paths,
            )
            label = await file_transfer.remote_source_label(u.session_id) if unavailable else ""
            result = await asyncio.to_thread(
                lambda: result_files.attach(
                    authz, paths=req.paths, dest_dir=req.dest_dir,
                    unavailable=unavailable, remote_label=label,
                )
            )
    except result_files.AttachRefused as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from None
    if result.landed:
        file_transfer.schedule_inbox_fanout(
            authz.target_agent, [r["landed_path"] for r in result.landed],
            origin_user_sub=authz.owner_sub,
        )
    return {
        "run_id": authz.run_id,
        "target_agent": authz.target_agent,
        "same_tree": authz.same_tree,
        "files": result.landed,
        "named": result.named,
        "skipped": result.skipped,
        "total_bytes": sum(int(r["bytes"]) for r in result.landed + result.named),
        "max_files": result.max_files,
        "max_per_run": result.max_per_run,
        "attached": result.attached,
    }


class AdoptProjectRequest(BaseModel):
    project_id: str


@router.post("/v1/delegation/adopt")
async def adopt_project(
    req: AdoptProjectRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Take over an existing delegation project as its orchestrator.

    The caller's own chat (resolved from its session token) is stamped
    ``delegate_role='orchestrator'`` + the project slug, so a session that
    picks a project up from its board/handoff gets the Dock and the sidebar
    accent without having to spawn a lane first. The previous orchestrator
    keeps its historical stamp — the lane graph merges by project_id.
    Idempotent; visibility mirrors the peek rule (own history pool, own
    workers, or admin)."""
    u = require_auth(user)
    await asyncio.to_thread(_require_delegation_enabled)
    project_id = (req.project_id or "").strip()
    if not _PROJECT_ID_RE.match(project_id):
        raise HTTPException(
            400,
            "project_id must be a short slug: lowercase letters, digits, "
            "'-' or '_' (max 64 chars).",
        )
    _, owner, caller_chat_id, caller_chat = await asyncio.to_thread(
        _caller_visibility, u, x_agent_name,
    )
    if not caller_chat_id:
        raise HTTPException(
            400,
            "Adoption needs a session-bound chat — call this from the "
            "session that should take over the project.",
        )
    rows = await asyncio.to_thread(task_store.list_chats_by_project, project_id)
    lanes = [
        r for r in rows
        if r["id"] != caller_chat_id
        and (u.is_admin or r.get("user_sub") == owner
             or r.get("parent_chat_id") == caller_chat_id)
        and (u.acting_sub is None or holds_place(u, r.get("agent") or ""))
    ]
    if not lanes:
        raise HTTPException(
            404,
            f"No delegation project '{project_id}' is visible to you — "
            "adopt an existing project's slug, or start one by passing "
            "project_id on a delegate call.",
        )
    await asyncio.to_thread(
        task_store.update_chat, caller_chat_id,
        delegate_role="orchestrator", project_id=project_id,
    )
    _broadcast_orchestrator_stamp(cast("dict", caller_chat), project_id)
    logger.info(
        "Project adopted: project=%s chat=%s "
        "by=%s lanes=%s",
        project_id, caller_chat_id, u.sub or u.agent or '-', len(lanes)
    )
    return {
        "ok": True,
        "project_id": project_id,
        "chat_id": caller_chat_id,
        "lanes": [
            {
                "id": r["id"],
                "title": r.get("title") or "",
                "agent": r.get("agent", ""),
                "delegate_role": r.get("delegate_role") or "",
            }
            for r in lanes[:20]
        ],
    }


# --- visibility: list / peek ------------------------------------------------

_PEEK_CONTENT_CAP = 4000  # per-message char cap — peeks inform, not replay


def _require_delegation_enabled() -> None:
    state = mcp_store.get_mcp_state("delegation-mcp")
    if not state or not state.get("enabled"):
        raise HTTPException(
            status_code=403,
            detail="Delegation is disabled on this platform (delegation-mcp is turned off).",
        )


def _caller_visibility(
    u: UserContext, x_agent_name: str | None,
) -> tuple[str, str, str, dict | None]:
    """(source_agent, owner, caller_chat_id, caller_chat) — the caller's
    visibility anchors.

    ``owner`` is the chat-history pool the caller's identity owns (real sub,
    or the synthetic ``agent::<slug>`` for shared-only agents / no-user
    service callers). ``caller_chat_id`` resolves from the caller's OWN
    session token — lineage authority for its spawned workers — and
    ``caller_chat`` is that row (the adopt route stamps and announces it
    without a second read). Only the master key names its agent by
    ``X-Agent-Name``."""
    source_agent = u.agent or (x_agent_name if u.is_service else None) or ""
    acting = u.acting_sub
    if acting is not None:
        owner = chat_history_owner(source_agent, acting) if source_agent else acting
    elif source_agent:
        owner = shared_chat_owner(source_agent)
    else:
        owner = ""
    caller_chat = task_store.get_chat_by_session(u.session_id) if u.session_id else None
    caller_chat_id = caller_chat["id"] if caller_chat else ""
    return source_agent, owner, caller_chat_id, caller_chat


#: Why a peek refuses a call and the record after it.
CALLS_ARE_READ_FENCED = "A phone call and the record after it are read with the conversations tool."


def _is_call_or_wrapup(chat: dict) -> bool:
    """A conversation of the agent's Conversations tab, or a wrap-up's run
    after one: a caller's words, and a model's answers they steered. The
    conversations tool reads them, each fenced as data (one owner); a peek
    would hand them to a model raw."""
    from core.session.visibility import _run_for_chat
    from services.scheduler import task_kinds
    if is_phone_chat_owner(chat.get("user_sub")):
        return True
    run = _run_for_chat(chat)
    return run is not None and run.get("task_type") == task_kinds.RUN_WRAPUP


def _nouser_edge_peek(u: UserContext, chat: dict) -> bool:
    """May a NO-USER session peek this chat via a delegation edge?

    Agent-shape only — the target's shared ``agent::`` pool or its
    AGENT-SCOPE task-run chats (run-row rule; a user-scope run has a creator
    to protect and no user on this side to match it). Per-user chat pools
    are never reachable: there is no user to follow (rule 1).
    """
    chat_agent = chat.get("agent") or ""
    if not chat_agent or chat_agent not in nouser_read_targets(u):
        return False
    owner = chat.get("user_sub") or ""
    if owner == shared_chat_owner(chat_agent):
        return True
    if is_task_chat_owner(owner) or session_kind.of_chat(chat) is session_kind.TASK:
        from core.session.visibility import _run_for_chat
        run = _run_for_chat(chat)
        if run is not None:
            return (run.get("scope") or "agent") != "user"
    return False


def _session_row(chat: dict, caller_chat_id: str) -> dict:
    return {
        "chat_id": chat["id"],
        "title": chat.get("title") or "",
        "status": lane_status.chat_status(chat["id"]),
        "agent": chat.get("agent") or "",
        "updated_at": chat.get("updated_at") or "",
        "origin": chat.get("origin") or "",
        "parent_chat_id": chat.get("parent_chat_id") or "",
        "project_id": chat.get("project_id") or "",
        "is_current": chat["id"] == caller_chat_id,
    }


@router.get("/v1/delegation/sessions")
async def list_delegation_sessions(
    limit: int = 30,
    agent: str | None = None,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """The caller's visibility set. Live status derived per row.

    Default (no ``agent``): its identity's own chats on its own agent plus
    workers its chat spawned (any agent) — the pre-C2 set, unchanged.

    ``agent=<slug>`` / ``agent=all`` (C2, user-backed callers): reads
    follow the user — the pools the acting user could open in the dashboard
    on that agent (their per-user chats, the shared ``agent::`` pool of a
    Shared-only agent) PLUS its task-run chats under the run-row rule
    (agent-scope runs for anyone with agent access, user-scope runs only for
    their creator). A no-user session's cross-agent reach is its DELEGATION
    roster instead: agent-shape pools only — the target's shared
    ``agent::`` pool + its agent-scope task-run chats, never per-user chats
    (there is no user to follow). No edge → 403."""
    u = require_auth(user)
    await asyncio.to_thread(_require_delegation_enabled)
    limit = max(1, min(limit, 100))
    source_agent, owner, caller_chat_id, _ = await asyncio.to_thread(
        _caller_visibility, u, x_agent_name,
    )

    if agent:
        acting = u.acting_sub
        nouser_slugs: list[str] | None = None
        if acting is None:
            edge_reach = await asyncio.to_thread(nouser_read_targets, u)
            if agent == "all":
                nouser_slugs = sorted(edge_reach | ({u.agent} if u.agent else set()))
            elif agent == u.agent or agent in edge_reach:
                nouser_slugs = [agent]
            else:
                raise HTTPException(
                    403,
                    "This session has no user identity; its cross-agent "
                    f"visibility is its delegation targets — '{agent}' "
                    "is not on this agent's roster.",
                )
        elif agent != "all" and not u.can_access_agent(agent):
            raise HTTPException(403, f"No access to agent '{agent}'")

        def _gather_cross() -> list[dict]:
            from storage.agents import agent_store as _agent_store
            if nouser_slugs is not None:
                slugs = nouser_slugs
            elif agent == "all":
                slugs = (_agent_store.get_agent_slugs() if u.is_admin
                         else sorted(set(u.agents) | ({u.agent} if u.agent else set())))
            else:
                slugs = [agent]
            rows: dict[str, dict] = {}
            for slug in slugs:
                # No-user callers read agent-shape pools (rule 1: no user
                # to follow); user-backed callers read the acting user's
                # dashboard pools.
                pool_owner = (shared_chat_owner(slug) if acting is None
                              else chat_history_owner(slug, acting))
                # Below the editor tier the agent's own work stays out: its
                # runs and the pool's delegated workers.
                hide = not u.sees_agent_automations(slug)
                for c in task_store.list_chats(pool_owner, agent=slug, limit=limit,
                                               hide_agent_runs=hide and pool_owner != acting):
                    rows[c["id"]] = c
                for c in task_store.list_task_chats(slug, acting or "", limit=limit,
                                                    own_only=hide):
                    rows[c["id"]] = c
            merged = sorted(rows.values(), key=lambda c: c.get("updated_at") or "",
                            reverse=True)[:limit]
            return [_session_row(c, caller_chat_id) for c in merged]

        return {"sessions": await asyncio.to_thread(_gather_cross)}

    def _gather() -> list[dict]:
        rows: dict[str, dict] = {}
        if owner:
            for c in task_store.list_chats(owner, agent=source_agent or None, limit=limit):
                rows[c["id"]] = c
        if caller_chat_id:
            for c in task_store.list_chats_by_parent(caller_chat_id, limit=limit):
                rows[c["id"]] = c
        merged = sorted((c for c in rows.values()
                         if u.acting_sub is None or holds_place(u, c.get("agent") or "")),
                        key=lambda c: c.get("updated_at") or "", reverse=True)[:limit]
        return [_session_row(c, caller_chat_id) for c in merged]

    return {"sessions": await asyncio.to_thread(_gather)}


@router.get("/v1/delegation/sessions/{chat_id}/peek")
async def peek_delegation_session(
    chat_id: str,
    depth: int = 0,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Recent turns of one visible session, live-inclusive.

    DB rows carry the finished turns. A HEADLESS chat mid-turn additionally
    returns the in-progress turn from the live pump state (partial text +
    tool activity, marked ``in_progress``); interactive chats persist
    incrementally at message granularity, so their mid-turn content is
    already in the DB rows as it lands. Default: the last user + last
    assistant message; ``depth`` returns the last N user/assistant rows."""
    u = require_auth(user)
    await asyncio.to_thread(_require_delegation_enabled)
    _, owner, caller_chat_id, _ = await asyncio.to_thread(
        _caller_visibility, u, x_agent_name,
    )

    chat = await asyncio.to_thread(task_store.get_chat, chat_id)
    if not chat:
        raise HTTPException(404, f"No chat '{chat_id}'.")
    if await asyncio.to_thread(_is_call_or_wrapup, chat):
        raise HTTPException(403, CALLS_ARE_READ_FENCED)
    # Own history pool (any agent — covers task-surface worker chats the
    # caller's identity owns) or a worker this chat spawned. Beyond that (C2):
    # reads follow the user — anything the ACTING USER could open in the
    # dashboard is peekable (cross-agent per-user pools, shared ``agent::``
    # pools, task-run chats via their run row). ``can_access_chat`` IS the
    # dashboard's own rule, so the two surfaces can never disagree. No-user
    # callers get the owner/lineage rule plus their DELEGATION edges
    # (agent-shape only) — never the user-derived fallback.
    own = bool((owner and chat.get("user_sub") == owner)
               or (caller_chat_id and chat.get("parent_chat_id") == caller_chat_id))
    # A person with no place on the chat's agent reads none of its chats.
    if own and u.acting_sub is not None and not holds_place(u, chat.get("agent") or ""):
        own = False
    if not own:
        if u.acting_sub is not None:
            from core.session.visibility import can_access_chat
            allowed = await asyncio.to_thread(can_access_chat, u, chat)
        else:
            allowed = await asyncio.to_thread(_nouser_edge_peek, u, chat)
        if not allowed:
            raise HTTPException(403, "This session is not in your visibility set.")

    # Live in-progress turn (headless pump): snapshot SYNCHRONOUSLY on the
    # event loop — the pump mutates these dicts in place on this same loop,
    # so no await may sit between the read and the copy, and raw refs must
    # never cross into a worker thread. ``_db_msg_cutoff_id`` fences the
    # persist/live seam: DB rows above the snapshot's cutoff belong to a
    # turn that persisted mid-request and would duplicate the live copy.
    from copy import deepcopy

    from core.events.stream_pump import _active_pumps
    from core.session.session_state import _chat_streaming_state
    live_snapshot: list[dict] = []
    cutoff: int | None = None
    _pump = _active_pumps.get(chat_id)
    if _pump is not None and not _pump.is_done:
        cutoff = _pump._db_msg_cutoff_id
        _live = _chat_streaming_state.get(chat_id)
        if _live and _live.get("live_blocks"):
            live_snapshot = deepcopy(_live["live_blocks"])

    def _render_live(blocks: list[dict]) -> str:
        parts: list[str] = []
        for b in blocks:
            bt = b.get("type")
            if bt == wire.LIVE_TEXT and b.get("content"):
                parts.append(str(b["content"]))
            elif bt == wire.PERSISTED_TOOL:
                label = b.get("summary") or b.get("name") or "tool"
                state = "running" if b.get("active") else "done"
                parts.append(f"[tool {state}: {label}]")
        return "\n".join(parts)

    def _peek() -> dict:
        rows = task_store.get_chat_messages(chat_id)
        if cutoff is not None:
            rows = [m for m in rows if int(m.get("id") or 0) <= cutoff]
        turns = [
            m for m in rows
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]
        if depth > 0:
            picked = turns[-min(depth, 50):]
        else:
            picked = [m for m in (
                next((m for m in reversed(turns) if m["role"] == "user"), None),
                next((m for m in reversed(turns) if m["role"] == "assistant"), None),
            ) if m]
            picked.sort(key=lambda m: m.get("id") or 0)
        messages = []
        for m in picked:
            content = m["content"]
            if len(content) > _PEEK_CONTENT_CAP:
                content = content[:_PEEK_CONTENT_CAP] + "\n… [truncated]"
            messages.append({"role": m["role"], "content": content})
        if live_snapshot:
            partial = _render_live(live_snapshot)
            if partial:
                if len(partial) > _PEEK_CONTENT_CAP:
                    partial = partial[:_PEEK_CONTENT_CAP] + "\n… [truncated]"
                messages.append({
                    "role": "assistant", "content": partial,
                    "in_progress": True,
                })
        return {
            "chat_id": chat_id,
            "title": chat.get("title") or "",
            "agent": chat.get("agent") or "",
            "status": lane_status.chat_status(chat_id),
            "messages": messages,
            "truncated": len(turns) > len(picked),
        }

    return await asyncio.to_thread(_peek)

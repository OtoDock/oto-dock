"""Meeting agent config + prompt builders.

Pure-ish builders factored out of ``services.meetings.meeting_orchestrator``: the
meeting-agent system-prompt suffix, the per-participant ``AgentConfig``
builder, the per-turn prompt builder, and the tolerant ``direct_to`` argument
parser. No shared mutable meeting state lives here — the round loop, the live
turn runners, and the ``_meeting_session_layers`` registry stay in the
orchestrator.

``meeting_orchestrator`` re-exports these names so existing call sites and
tests (``meeting_orchestrator.build_meeting_agent_config`` /
``_parse_directed_agents`` / ``build_turn_prompt``) are unchanged.
"""

import asyncio
import functools
import json
import logging
from typing import cast

import config
from auth.path_policy import SecurityContext, build_permission_context
from core.execution_layer import AgentConfig
from core.session import session_kind
from services.engines import subscription_pool
from services.mcp import dynamic_context, mcp_registry
from storage import database as task_store
from storage.agents import agent_store

logger = logging.getLogger("otodock")


# ---------------------------------------------------------------------------
# Meeting agent config
# ---------------------------------------------------------------------------

_MEETING_AGENT_SUFFIX = """

---

## Meeting Agent Rules

You are participating in a multi-agent meeting (no interactive user prompts).

- **Be concise** — each response should be 1-3 paragraphs max. Provide data, not filler.
- **ALWAYS call `direct_to(agents=[...])` exactly ONCE, as the LAST action of your response, then END your turn immediately** — no further text and no repeat calls (repeats only waste slow round-trips; the last call wins). Text written after the call is discarded.
- **A turn is: gather what you need with tools, write your message, route, stop.** The agents you address speak only AFTER your turn ends, and their replies reach you as transcript in your NEXT turn. Never wait for a reply inside your turn — no polling, no `sleep`, no peeking at their sessions or tasks. The platform denies every tool call that follows a routing call in the same turn.
- **Write your full message as normal response text BEFORE calling `direct_to`.** The tool only routes — its arguments are NOT shown to the other agents; anything you put in them is lost.
  If you don't call direct_to, your response broadcasts to ALL participants and they ALL respond — avoid this unless the moderator explicitly wants input from everyone.
- **The other participants receive ONLY the response text you write.** They can NOT see your tool results or your thinking. After gathering data with tools you MUST write the findings out as plain response text before routing — otherwise the others receive nothing and the meeting stalls on a restatement round.
- **As participant**: After delivering your report or answering a question, **always direct back to the moderator** — not to other participants. Only direct to another participant if the moderator explicitly asked you to coordinate with them.
- **As participant**: When you have nothing more to add, call `propose_conclude` or `leave_meeting` immediately — do NOT say "nothing further" without using one of these tools.
- **As moderator**: Direct to specific agents with clear questions. Use `end_meeting` to conclude — write the summary as response text, then call it, then stop (memory writes are the one tool still allowed after a routing call).
- **Do NOT** repeat or summarize information already shared by other participants.
- **Do NOT** respond just to acknowledge — only speak when you have new information or a question.
- **Do NOT** use the Agent tool, background subagents, or delegate_task during meetings.
"""


async def build_meeting_agent_config(
    agent_name: str,
    meeting: dict,
    session_id: str,
    *,
    kept: tuple[str, str] | None = None,
) -> AgentConfig:
    """Build AgentConfig for a meeting participant session. ``kept``: the
    engine and model the participant's session ran on, for a start again."""
    scope = meeting["scope"]
    created_by = meeting.get("created_by")

    # Resolve identity + visibility exactly like the task builder
    # (core/config/task_config_builder.py). This is what forces a Shared-only
    # participant to AGENT scope even inside a user-scope meeting:
    # ``resolve_task_identity`` returns ``creds_user_sub=None`` / ``scope='agent'``
    # for a Shared-only agent (its files and tool accounts are the agent's;
    # who pays is ``core/config/spender.py``'s: the creator of a person's
    # meeting, every participant included), and ``resolve_visibility`` clamps
    # the mount + owns session_scope / config_visible / available_scopes for
    # the prompt + sandbox decouple.
    from core.config.task_config_builder import resolve_task_identity
    from core.session.visibility import SCOPE_AGENT, is_shared_only, resolve_visibility

    def _participant_reads():
        # Every read of the participant's identity, one worker-thread job: the
        # identity and visibility, the delegation targets (user scope: the
        # creator's own agents), the agent row.
        identity = resolve_task_identity(agent_name, scope, created_by,
                                         cap=meeting.get("role_cap") or "")
        vis = resolve_visibility(
            agent_name,
            username=identity.username or "",
            user_role=identity.role or "",
            user_sub=identity.creds_user_sub or "",
            scope_override=identity.scope,
        )
        shared_only = is_shared_only(agent_name)
        db_targets = agent_store.get_delegation_targets(agent_name)
        if identity.scope == "user" and identity.creds_user_sub:
            user_agents = set(task_store.get_user_agents(identity.creds_user_sub))
            targets = [t for t in db_targets if t in user_agents]
        else:
            targets = db_targets
        return (identity, vis, shared_only, targets,
                agent_store.is_admin_only(agent_name), agent_store.get_agent(agent_name))

    (identity, vis, _shared_only, resolved_targets,
     is_admin_only, agent_info) = await asyncio.to_thread(_participant_reads)
    # The engine: the payer's own AI engine on the agent (``engine_of_work``),
    # chosen once at the participant's first start. A start again keeps the
    # engine and model its session ran on, so it resumes its own conversation.
    if kept:
        execution_path, work_model = kept
    else:
        from core.config import spender as _spender
        from services.engines.engine_resolution import engine_of_work
        payer_sub = (await asyncio.to_thread(_spender.meeting_spender, meeting, agent_name)).sub
        work = await asyncio.to_thread(engine_of_work, agent_name, payer_sub)
        execution_path, work_model = work.engine, work.model
    task_username = identity.username           # REAL creator (attribution); "" for agent scope
    task_role = identity.role
    user_sub_for_creds = identity.creds_user_sub  # None for agent scope
    # A participant that would run as the agent below the editor tier is
    # refused here, before any seat (every engine's start refuses it too): a
    # Shared-only participant its creator holds below editor, and an
    # agent-scope meeting whose creator lost the editor tier after convening
    # it (the create route judged them then).
    from auth import roles as _roles
    from auth.providers import acting_role_of
    from core.sandbox.session_config_dir import refuse_agent_state_below_editor
    refuse_agent_state_below_editor(vis.mount_scope, task_role or "", shared_only=_shared_only)
    if scope == SCOPE_AGENT and created_by:
        from storage.pg import run_db

        def _creator_role() -> str | None:
            return acting_role_of(created_by, agent_name) if task_store.get_user(created_by) else None

        creator_role = await run_db(_creator_role)
        if creator_role is not None and identity.role_cap:
            creator_role = _roles.capped(creator_role, identity.role_cap)
        if creator_role is not None and not _roles.can_edit(creator_role):
            refuse_agent_state_below_editor(SCOPE_AGENT, creator_role, shared_only=_shared_only)

    # Per-session ctx for ${session.*} resolution in MCP agent_env declarations
    session_task_owner = cast("str", user_sub_for_creds) if identity.scope == "user" else ""  # a user-scope identity carries its creator
    session_task_username = task_username if (session_task_owner and task_username) else ""

    # Resolve the execution target + placement facts BEFORE the MCP config /
    # prompt below, so device-local MCPs (computer / browser / app control)
    # attach only on a satellite that grants the capability. Meetings inherit
    # the creator's user_sub for target resolution (user-paired override) or
    # fall to the agent-level default (admin-paired). Resolve ONCE (user
    # override > agent default > local) so SecurityContext metadata and
    # AgentConfig.execution_target agree; placement_of expects the RESOLVED
    # target (the raw DB default mislabeled user-override targets). The
    # payer's engine may run on the platform's place alone, whatever the
    # agent's place is.
    from core import placement as _placement
    from services.remote import remote_status
    from storage import remote_store as _remote_store
    resolved_target = remote_status.engine_place(execution_path) or (await asyncio.to_thread(functools.partial(
        remote_status.resolve_execution_target,
        agent_name, user_sub_for_creds, task_role, updating_stands=True,
    )))[0]
    # The compute machine that serves the platform's place takes the
    # participant: its session on Claude Code and Codex, its tool processes
    # on an engine whose tools the proxy manages. One that shares the
    # platform's folders: every participant of a meeting works on one copy.
    compute_row = await asyncio.to_thread(functools.partial(
        remote_status.compute_row_for, resolved_target, execution_path, shared_folder=True,
    ))
    # A machine still in its update is waited for, a bounded time, before its
    # tools are built; past the wait the participant is refused.
    from services.remote import machine_away
    target = await machine_away.settled_placement(resolved_target, user_sub_for_creds, agent_name,
                                                  compute=compute_row)
    target_browser = await asyncio.to_thread(
        _remote_store.get_target_browser_settings, target,
    )
    # The participant's SecurityContext carries the KIND and the LABEL of
    # its placement and no more — no machine id, no home, no agents dir, no
    # pairing flag, no grants — exactly what it carried before the
    # descriptor: a remote participant fail-closes satellite paths and
    # device tools, is reached by neither live refresher nor the
    # revocation check, and a Codex participant's sandbox mode ignores the
    # machine's flag. Carrying the full object would open all five (the task
    # builder does), so it is not carried here. A compute placement stays
    # whole: the layer and admission read the machine off it, the relayed
    # tools open by its id and their callbacks are admitted by it.
    context_placement = (target if target.kind == _placement.KIND_COMPUTE
                         else _placement.PlacementCapabilities(kind=target.kind, label=target.label))

    # Codex needs the MCP config in TOML (config.toml [mcp_servers.*]), not the
    # Claude JSON format — a JSON blob written into config.toml makes Codex's
    # parser exit 1. Mirrors core/config/config_builder.py (the chat path).
    from core.session.session_manager import capabilities_for_path
    mcp_format = capabilities_for_path(execution_path).mcp_config_format

    # The agent's tool limits for a participant: the chats column behind a
    # person (a user-scope meeting), the runs column behind none.
    from services.mcp import tool_limits
    limits = await asyncio.to_thread(
        tool_limits.load, agent_name, tool_limits.governs_of(external=False, person=identity.person))
    mcp_config, credential_env, excluded_mcps, secret_bundles, bash_env_keys = (
        await asyncio.to_thread(
            mcp_registry.build_session_mcp_config,
            agent_name,
            user_sub_for_creds,
            session_id=session_id,
            task_mode=True,
            limits=limits or None,
            # ALSO match "meeting" in exclude_from (union with "task") — keeps
            # the tool config in step with the prompt catalog, which filters by
            # client_type "meeting".
            meeting_mode=True,
            task_scope=identity.scope,
            delegation_targets=resolved_targets,
            extra_mcps=["meetings-mcp"],
            mcp_config_format=mcp_format,
            task_owner=session_task_owner,
            task_username=session_task_username,
            placement=target,
            target_browser=target_browser,
            # The audience gate of a participant's role: a Direct LLM
            # participant's tool manager reads this build alone.
            user_role=task_role,
            username=task_username,
        )
    )

    # The session token names the meeting's person (the creator of a
    # user-scope meeting; nobody for an agent-scope one and for a Shared-only
    # participant), as the task builder's does: credential_env carries it to
    # the process, the daemon and a Codex config's stdio MCPs, where the
    # layer's own token would name nobody. Its iat is the session's floor.
    from auth.session_token import mint_session_env
    credential_env = credential_env if credential_env is not None else {}
    token_minted_at = mint_session_env(
        credential_env, session_id, agent_name, user_sub_for_creds or "", external="",
        role=task_role or "", cap=identity.role_cap,
    )

    # A Codex config gets the credential environment written in; the
    # bash-only git entries stay out of the file.
    mcp_config = await asyncio.to_thread(
        mcp_registry.inject_toml_credentials, mcp_config, credential_env,
        mcp_format=mcp_format, exclude_keys=bash_env_keys,
    )

    _attached = [m for m in (await asyncio.to_thread(
        mcp_registry.get_agent_mcps, agent_name, placement=target) or [])
        if m.name not in (excluded_mcps or {})]
    limit_pairs = tool_limits.grants(limits, _attached, forced=("meetings-mcp",))
    from services.community import community_persona
    persona_parts = await asyncio.to_thread(community_persona.parts_word, agent_name)
    task_security = SecurityContext(
        role=task_role,
        role_cap=identity.role_cap,
        username=task_username,
        agent=agent_name,
        is_admin_agent=is_admin_only,
        placement=context_placement,
        tool_limits=limit_pairs,
        persona_parts=persona_parts,
        # Visibility-modes: a Shared-only participant mounts agent scope even in a
        # user-scope meeting (no user dirs; shared workspace) — drives the prompt's
        # scope/folder variants + the sandbox mount decouple.
        session_scope=vis.mount_scope,
        config_visible=vis.config_visible,
        available_scopes=vis.available_scopes,
        # PINNED False: meetings record the real convener, so a naive
        # provenance thread would grant a manager-convened agent-scope
        # meeting knowledge RW — meetings are conversation, not curated
        # schedules, and stay outside the knowledge_rw opt-in.
        knowledge_rw=False,
    )

    # Pass user_sub + user_role so manifest agent_context blocks
    # resolve ${account.*}, ${credential.*}, ${user.*} tokens for the
    # right scope. Agent-scope meetings fall back to service accounts.
    # Async — builder blocks invoke remote MCP tools.
    assigned_mcp_names = [m.name for m in (await asyncio.to_thread(
        mcp_registry.get_agent_mcps, agent_name, placement=target,
    ) or [])
        # Only the MCPs that attach describe themselves, as in a chat and a
        # task: a tool a meeting leaves out is never named in its prompt.
        if m.name not in (excluded_mcps or {})]
    dynamic_contexts = await dynamic_context.get_dynamic_contexts(
        agent_name, assigned_mcp_names,
        user_sub=user_sub_for_creds or "",
        user_role=task_role or "",
        delegation_targets=resolved_targets,
        # Pre-resolved off-loop like the chat/task builders (providers are
        # no-I/O): participants get the layered delegation roster too, and
        # the meetings block follows the creator's access in user-scope
        # meetings (agent-scope passes "" → roster fallback).
        delegation_roster=await asyncio.to_thread(
            dynamic_context.build_delegation_roster, resolved_targets,
            user_sub_for_creds or "",
        ),
        meetings_access=await asyncio.to_thread(
            dynamic_context.build_meetings_access,
            user_sub_for_creds or "", task_role or "",
        ),
        # Agent-scope participants are no-user sessions and may read their
        # delegation targets during the meeting (the edge is the grant).
        nouser_reads=not user_sub_for_creds,
    )

    # In a worker thread (the files, the memory and the tree walk), as the
    # chat and task builders do.
    agent_prompt = await asyncio.to_thread(
        config.build_agent_prompt,
        agent_name,
        username=vis.mount_username,
        role=task_role,
        excluded_mcps=excluded_mcps or None,
        dynamic_contexts=dynamic_contexts or None,
        sandboxed=True,
        client_type=session_kind.MEETING.name,
        placement=target,
        mount_shared=vis.mount_shared,
        execution_path=execution_path or "",
        tool_limits=limit_pairs or None,
        session_id=session_id,
    )
    agent_prompt = (agent_prompt or "") + build_permission_context(
        task_security,
        assigned_mcp_names=tuple(assigned_mcp_names),
        execution_path=execution_path or "",
    )
    agent_prompt += _MEETING_AGENT_SUFFIX

    # Resolve model and effort from agent's configured defaults (store reads)
    resolved_model, resolved_effort = await asyncio.to_thread(
        lambda: (work_model or config.get_cli_model(agent_name, layer=execution_path),
                 config.get_cli_effort(agent_name)))

    # PROXY_TASK_OWNER/USERNAME/SCOPE flow to MCPs via manifest agent_env
    # declarations using ${session.*} tokens (resolved at config-build time
    # above). No direct injection here — declared in: meetings-mcp,
    # notifications-mcp, schedules-mcp, delegation-mcp manifest.json.
    extra_env: dict[str, str] = {}

    # Prepare the persistent config dir — .codex/ for Codex, .claude/ otherwise.
    # Single source of truth so the builders can't drift (a Codex meeting agent
    # whose config landed in .claude/ would crash at init). See
    # core.sandbox.sandbox.ensure_persistent_agent_dir.
    from core.sandbox.sandbox import ensure_persistent_agent_dir
    from core.sandbox.session_config_dir import session_home_for
    host_claude_dir = await asyncio.to_thread(
        ensure_persistent_agent_dir,
        agent_name,
        execution_path=execution_path,
        username=task_username,
        scope=scope,
    )
    home = session_home_for(host_claude_dir, session_id, execution_path=execution_path, ctx=task_security)

    # The account, through the one owner (``core/config/spender.py``): a
    # meeting a person starts is theirs, every participant included; an
    # agent-scope meeting the agent's. A refusal (the pool's cap, a person
    # with no account or who lost the agent) fails the meeting with the
    # reason, rather than a participant starting with an empty key.
    from core.config import spender
    payer = await asyncio.to_thread(spender.meeting_spender, meeting, agent_name)
    spent = await asyncio.to_thread(functools.partial(
        spender.spend_env, payer, execution_path, model=resolved_model, agent_info=agent_info,
        # The same key the layer binds with: a participant shares the
        # agent's sign-in folder with the agent's live chats.
        sticky_scope=subscription_pool.scope_key_for(resolved_target, str(host_claude_dir), home),
        agent=agent_name))
    subscription_id = spent.subscription_id
    extra_env.update(spent.env)

    return AgentConfig(
        agent_name=agent_name,
        # Meeting creator — routes MCP-install progress to their dashboard
        # (install_registry participant). "" for agent-scope meetings.
        user_sub=created_by or "",
        system_prompt=agent_prompt,
        mcp_config_path=str(mcp_config) if mcp_config else "",
        credential_env=credential_env,
        mcp_secret_bundles=secret_bundles or {},
        excluded_mcps=frozenset(excluded_mcps or ()),
        permission_mode="auto",
        client_type=session_kind.MEETING.name,
        model=resolved_model,
        effort=resolved_effort,
        resume=False,
        token_minted_at=token_minted_at,
        extra_env=extra_env,
        security_context=task_security,
        subscription_id=subscription_id,
        subscription_user_sub=spent.bound_sub,
        sandbox_host_claude_dir=str(host_claude_dir),
        session_home=home,
        execution_target=resolved_target,
        execution_path=execution_path,
    )


# ---------------------------------------------------------------------------
# Turn prompt builder
# ---------------------------------------------------------------------------

def build_turn_prompt(meeting: dict, agent_slug: str, transcript: list[dict],
                      prompt_type: str = "normal",
                      propose_from: str | None = None) -> str:
    """Build the prompt for an agent's turn.

    prompt_type:
        "start"    — moderator's opening turn
        "normal"   — regular turn with transcript since last spoke
        "wrapup"   — auto-queued moderator wrap-up
        "checkin"  — auto-queued moderator check-in (3+ turns without speaking)
        "conclude_proposal" — moderator deciding on propose_conclude
        "restate"  — agent's previous turn ran tools but relayed no findings
    """
    topic = meeting["topic"]
    participants = _roster(meeting)
    meeting_id = meeting["id"]

    agent_has_spoken = any(e["agent"] == agent_slug for e in transcript)

    # Transcript since agent's last turn
    relevant: list[dict] = []
    if agent_has_spoken:
        for entry in reversed(transcript):
            if entry["agent"] == agent_slug:
                break
            relevant.insert(0, entry)
    else:
        relevant = list(transcript)

    # Format transcript
    transcript_lines = []
    for entry in relevant:
        ad = agent_store.get_agent(entry["agent"])
        name = (ad or {}).get("display_name", entry["agent"])
        if entry.get("role") == "user":
            name = f"{name} (human)"
        # A speaker's thinking never reaches the other participants (the
        # rules above tell them so); only the response text does.
        transcript_lines.append(f"**{name}**: {entry['content']}")
        tools = entry.get("tools", [])
        if tools:
            tool_names = ", ".join(t.get("name", "?") for t in tools)
            transcript_lines.append(f"  _(used tools: {tool_names})_")

    transcript_section = ""
    if transcript_lines:
        label = "**Discussion so far:**" if not agent_has_spoken else "**Since your last turn:**"
        transcript_section = label + "\n\n" + "\n\n".join(transcript_lines) + "\n\n"

    # Build header based on prompt type
    if prompt_type == "start" or not agent_has_spoken:
        roster_lines = []
        for slug in participants:
            data = agent_store.get_agent(slug)
            if data:
                name = data.get("display_name", slug)
                desc = data.get("description", "")
                role_tag = " — moderator" if slug == meeting["moderator"] else ""
                you_tag = " *(you)*" if slug == agent_slug else ""
                roster_lines.append(
                    f"- **{name}** (`{slug}`){you_tag}{role_tag}"
                    + (f" — {desc}" if desc else "")
                )
        header = (
            f"You are participating in a multi-agent meeting.\n\n"
            f"**Meeting ID**: `{meeting_id}`\n\n"
            f"**Topic**: {topic}\n\n"
            f"**Participants**:\n" + "\n".join(roster_lines) + "\n\n"
            f"**Tools available** (full ids — deferred-tool loading matches on the\n"
            f"exact name, so use these verbatim with ToolSearch `select:`):\n"
            f"- `mcp__meetings-mcp__direct_to(agents=[...])` — address specific agents (they respond next)\n"
            f"- `mcp__meetings-mcp__end_meeting(meeting_id)` — conclude the meeting (moderator only)\n"
            f"- `mcp__meetings-mcp__propose_conclude(meeting_id)` — propose ending (moderator decides)\n"
            f"- `mcp__meetings-mcp__leave_meeting(meeting_id)` — leave if nothing more to contribute\n\n"
        )
    else:
        header = ""

    # Footer based on prompt type
    if prompt_type == "conclude_proposal":
        footer = (
            f"\n**{propose_from or 'An agent'} proposes concluding the meeting.**\n"
            f"If you agree, call `end_meeting(\"{meeting_id}\")` and provide a summary.\n"
            f"If not, respond normally to continue the discussion."
        )
    elif prompt_type == "wrapup":
        footer = (
            f"\nThe discussion has concluded. Please provide a brief summary "
            f"and call `end_meeting(\"{meeting_id}\")` to close."
        )
    elif prompt_type == "checkin":
        footer = (
            f"\nYou haven't spoken for several turns. Review the discussion above "
            f"and contribute, redirect, or call `end_meeting(\"{meeting_id}\")` to conclude."
        )
    elif prompt_type == "restate":
        footer = (
            "\nYour last turn ran tools and routed onward, but your response text "
            "did not include your findings. The other participants can NOT see "
            "your tool results or your thinking — ONLY the plain response text "
            "you write is relayed to them (direct_to arguments are not shown "
            "either). Write your complete message now as plain response text — "
            "the concrete facts, findings, or answer — then call "
            "`direct_to(agents=[...])` again to deliver it."
        )
    elif prompt_type == "start":
        footer = (
            "Please open the discussion: write the agenda and your questions "
            "as response text, then call `direct_to(agents=[...])` once and "
            "stop. The addressed agents answer after your turn ends; their "
            "answers reach you in your next turn."
        )
    else:
        footer = "Please respond."

    return header + transcript_section + footer


def _roster(meeting: dict) -> list[str]:
    """The agents still in the meeting: the row's live list, which a leave
    and a removal through the route shorten, else the convened roster."""
    for key in ("active_participants", "participants"):
        try:
            names = json.loads(meeting.get(key) or "")
        except (TypeError, ValueError):
            continue
        if isinstance(names, list):
            return [n for n in names if isinstance(n, str)]
    return []


# The host chat's note keeps the moderator's words, the topic and the
# participant list to these many characters: one bounded line, the shape the
# title stripper drops (``storage/chat/chat_titles.PRELUDE_RE``).
PARENT_NOTE_SUMMARY_CHARS = 1500
PARENT_NOTE_TOPIC_CHARS = 200
PARENT_NOTE_NAMES_CHARS = 400


def _one_line(text: str, limit: int) -> str:
    words = " ".join((text or "").split())
    return words if len(words) <= limit else words[:limit].rstrip() + "…"


def parent_note(meeting: dict, *, turns: int, names: list[str], last_words: str,
                summary: bool, ended_at: str) -> str:
    """The note a concluded meeting leaves for its host chat's next turn: the
    host session never saw the meeting (its participants ran their own
    sessions), so it learns the outcome here. ``summary``: the moderator
    ended the meeting, so its last turn is the meeting's summary."""
    words = _one_line(last_words, PARENT_NOTE_SUMMARY_CHARS)
    label = "Summary" if summary else "The moderator's last turn"
    said = f"{label}: {words}" if words else "The moderator wrote no closing words."
    topic = _one_line(str(meeting.get("topic") or ""), PARENT_NOTE_TOPIC_CHARS)
    who = _one_line(", ".join(names), PARENT_NOTE_NAMES_CHARS)
    return (f'[Meeting "{topic}" ({meeting.get("id", "")}) ended '
            f"{ended_at} UTC after {turns} turns, with {who}. {said} "
            "The person sees the whole meeting in this chat; you have only this note.]")


def departure_entry(agent_slug: str, display_name: str) -> dict:
    """The transcript line an agent's departure leaves: every later prompt
    shows it, so the moderator stops addressing an agent that is gone. It
    queues nobody."""
    return {
        "agent": "system",
        "content": (f"{display_name or agent_slug} (`{agent_slug}`) is no longer in the "
                    "meeting; do not address them."),
        "thinking": "",
        "tools": [],
        "role": "system",
    }


# ---------------------------------------------------------------------------
# direct_to argument parsing
# ---------------------------------------------------------------------------

def _parse_directed_agents(raw) -> list[str] | None:
    """Tolerant parse of the direct_to `agents` argument. Models emit it as a
    JSON array, a JSON-encoded string, a bare agent name, or a comma list —
    a malformed value must never raise (it used to escape `json.loads` into
    the turn's catch-all, marking the agent failed: the dashboard's "Agent
    disconnected from meeting"). Returns None when nothing usable was given
    (caller keeps the prior routing)."""
    if isinstance(raw, list):
        names = [str(a).strip() for a in raw if str(a).strip()]
        return names or None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            parsed = json.loads(s)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            names = [str(a).strip() for a in parsed if str(a).strip()]
            return names or None
        if isinstance(parsed, str) and parsed.strip():
            return [parsed.strip()]
        # Bare agent name or comma-separated names
        names = [p.strip() for p in s.split(",") if p.strip()]
        return names or None
    return None

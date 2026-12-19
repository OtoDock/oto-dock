"""A session with tracked background work is not idle.

The Bash tool's ``run_in_background`` and a background subagent outlive the
turn that spawned them, and their only completion signals are a stdout
frame (commands) and a Stop hook (subagents). The idle reapers and the RAM
evictor read the two registries through here so a running job keeps its
session, up to ``BACKGROUND_WORK_CEILING_S``: past the ceiling the session
goes anyway, because a job that never ends must not pin a slot forever.
Reads never create a registry entry. A terminal has no stream to feed the
registries: its Stop hook's list of background work is read instead
(``names_terminal_work``, the terminal reaper's ``background-pending``).
"""

import config

#: The kinds a Claude terminal's Stop lists in ``background_tasks`` (the
#: CLI's own labels) that are work the agent started and whose end wakes the
#: terminal with a turn of its own. An allow-list: the CLI also lists its
#: housekeeping (``dream``, ``auto-mode scan``, ``memory import``), which
#: ends with no wake and no Stop, and kinds with no end this terminal waits on
#: (``teammate``, in the CLI's own process, and ``cloud session``, which runs
#: elsewhere); a kind a later CLI adds counts for nothing until it is read
#: here. Rare producers of these labels that need no agent action: an observer
#: sub-agent from an agent definition (the platform writes none) and the
#: Artifact tools' live monitors (denied).
TERMINAL_WORK_KINDS: frozenset[str] = frozenset(
    {"shell", "subagent", "workflow", "monitor", "MCP task"})


def names_terminal_work(kinds: list[str]) -> bool:
    """Whether a terminal's Stop report names background work it waits on."""
    return any(kind in TERMINAL_WORK_KINDS for kind in kinds)


def pending_background(session_id: str) -> tuple[int, int]:
    """``(background commands, background subagents)`` still running."""
    from core.events.bg_command_state import peek_bg_command_registry
    from core.session.session_state import peek_subagent_registry
    cmds = peek_bg_command_registry(session_id)
    subs = peek_subagent_registry(session_id)
    return (
        cmds.pending_count if cmds is not None else 0,
        subs.pending_count if subs is not None else 0,
    )


def background_pending_count(session_id: str) -> int:
    cmds, subs = pending_background(session_id)
    return cmds + subs


def holds_session(session_id: str) -> bool:
    """May an idle session not be closed: background work runs, or a tool's
    job the session started (``services/tool_jobs``), whose program ends with
    the session. The ONE answer every reaper and every close at a turn's end
    asks. It is not "the agent is working": a job holds nobody else back in
    the chat."""
    if background_pending_count(session_id):
        return True
    from services.tool_jobs import jobs as tool_jobs
    return bool(tool_jobs.running_in(session_id))


def running_jobs(session_id: str) -> frozenset[str]:
    """The ids of the commands and sub-agents still running."""
    from core.events.bg_command_state import peek_bg_command_registry
    from core.session.session_state import peek_subagent_registry
    regs = (peek_bg_command_registry(session_id), peek_subagent_registry(session_id))
    return frozenset(job for reg in regs if reg is not None for job in reg.spawned - reg.completed)


def background_work_ceiling() -> float:
    return float(config.BACKGROUND_WORK_CEILING_S)


def pending_summary(session_id: str) -> str:
    """"2 background command(s) + 1 background subagent(s)", or "" when
    nothing is running."""
    cmds, subs = pending_background(session_id)
    parts = []
    if cmds:
        parts.append(f"{cmds} background command(s)")
    if subs:
        parts.append(f"{subs} background subagent(s)")
    return " + ".join(parts)


#: How many of the jobs ``ended_sentence`` calls by their name.
_NAMED = 3


def jobs_named(session_id: str) -> str:
    """The running jobs of the session, each by the text its badge shows
    (``"build site", a sub-agent and 2 more``), "" when none runs or none
    is known."""
    from core.events.bg_command_state import peek_bg_command_registry, shorten_label
    from core.session.session_state import peek_subagent_registry
    jobs = [(reg.description_for(job), kind)
            for reg, kind in ((peek_bg_command_registry(session_id), "a command"),
                              (peek_subagent_registry(session_id), "a sub-agent")) if reg is not None
            for job in sorted(reg.spawned - reg.completed)]
    if not jobs:
        return ""
    said = [f'"{shorten_label(text, 60)}"' if text else kind for text, kind in jobs[:_NAMED]]
    if len(jobs) > _NAMED:
        said.append(f"{len(jobs) - _NAMED} more")
    last = said.pop()
    return f"{', '.join(said) + ' and ' if said else ''}{last}"


def ended_sentence(session_id: str) -> str:
    """The sentence a chat and its agent are told when the session is closed
    over running work, "" when nothing runs. Read before the close, which
    forgets the registries."""
    jobs = jobs_named(session_id)
    return f"This ended background work: {jobs}." if jobs else ""


def move_refusal(jobs: str) -> str:
    """A person's move refused while the agent runs background work in the
    chat (``turn_holder.work_named``: ``jobs`` "" when none is named)."""
    named = f": {jobs}" if jobs else ""
    return (f"The agent is still running background work in this chat{named}. "
            "Move the chat when it has finished, or ask the agent to stop it.")


def handover_busy(place: str, jobs: str | None) -> str:
    """A message that would move the chat first, refused while a turn or the
    agent's background work runs there (``place``: where the chat is;
    ``jobs``: ``turn_holder.work_named``, None while a turn runs)."""
    if jobs is None:
        return f"This chat is busy on {place}. Send your message again when its turn ends."
    named = f" ({jobs})" if jobs else ""
    return (f"This chat is busy on {place}: the agent is still running background work{named}. "
            "Send your message again when it has finished.")


#: The end of an agent's move that waited for its background work in vain.
MOVE_WORK_LATE = "the agent's background work did not finish in time."


def spare_reason(session_id: str, idle_s: float, *, ceiling_s: float | None = None) -> str:
    """Why an over-idle session must be kept: the running work it holds, or
    "" when nothing runs or the ceiling has passed (reap it)."""
    limit = background_work_ceiling() if ceiling_s is None else ceiling_s
    if idle_s > limit:
        return ""
    return pending_summary(session_id)

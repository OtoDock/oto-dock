"""Each session's sub-agent registry, fed by both execution layers: a spawn registered, its
completion marked once, the work still owed, and the wait for all of it (the chat monitor's
nudge and ``wait_for_bg_subagents`` read it)."""

import asyncio
import time

# ---------------------------------------------------------------------------
# Subagent registry — deterministic spawn/finish tracking (BOTH layers)
# ---------------------------------------------------------------------------

# Per-session subagent registry, fed by BOTH execution layers:
#  - Claude CLI: the translator on `task_started` + the SubagentStop hook on
#    completion.
#  - Codex: the per-thread background-sub-agent supervisor (`register_spawn` /
#    `mark_done` in core/layers/codex/remote.py).
# `reg.has_pending` / `reg.wait_all_done()` then drive the shared
# `_bg_agent_monitor` (chat nudge) + `ExecutionLayer.wait_for_bg_subagents`
# (tasks/delegation) for either layer. Replaces the old FIFO `task_notification`
# counting + 10s hook-silence heuristic with id-keyed, order-independent tracking.
_subagent_registries: dict[str, "SubagentRegistry"] = {}  # session_id → registry


class SubagentRegistry:
    """Deterministic per-session subagent tracking, fed by BOTH layers.

    **Claude CLI:** emits, for every subagent (foreground OR background), a
    ``task_started`` event carrying a stable ``task_id`` plus the spawning
    ``tool_use_id``; when the subagent finishes it fires a ``SubagentStop``
    hook whose ``agent_id`` equals that ``task_id`` (idle-safe, out-of-band
    HTTP) and a ``task_notification`` on stdout (a backup that stalls while
    the ``-p`` process is idle). This registry binds the two so completion is
    KNOWN, not guessed. Only ``task_type == "local_agent"`` agents are tracked —
    backgrounded ``local_bash`` work emits ``task_started`` + ``task_notification``
    but NO ``SubagentStop``, so gating on it would hang the completion wait.
    Workflow-internal agents live only inside ``task_progress`` and never emit a
    top-level ``task_started``, so they can't pollute the gate either.

    **Codex:** the session's per-thread background-sub-agent supervisor calls
    ``register_spawn(agent_id, agent_id)`` at main-turn end for each still-active
    (background) sub-agent and ``mark_done(agent_id)`` when its thread reaches its
    terminal — keyed by the sub-agent's thread id (which is also the dashboard
    ``tool_use_id``). Foreground/waited Codex subs aren't registered here (they
    complete within the turn).

    Keyed internally by ``task_id`` (CLI ``agent_id`` / Codex thread id). The
    dashboard correlates by ``tool_use_id``.
    """

    __slots__ = (
        "spawned", "completed", "reviewed", "pending_stops",
        "task_to_tuid", "labels", "descriptions", "workflow_tuids", "chat_id",
        "last_seen", "owned_alive", "background", "_all_done_event",
    )

    def __init__(self) -> None:
        self.spawned: set[str] = set()        # task_ids registered via task_started (whitelist)
        self.completed: set[str] = set()       # task_ids marked done (⊆ spawned)
        # Completed task_ids a review turn already named (a run's producer or
        # a chat monitor): only ``completed - reviewed`` is still owed one.
        self.reviewed: set[str] = set()
        self.pending_stops: set[str] = set()   # SubagentStop that raced ahead of task_started
        self.task_to_tuid: dict[str, str] = {}  # task_id → spawning tool_use_id
        # task_id → model-facing label ('"probe auth flow" [a7b95…]' for CLI
        # agents — the description from ``task_started`` plus the agentId the
        # model already holds as its SendMessage handle; bare description for
        # Codex subs). Composed by the registering layer; consumed by the
        # completion nudges. Empty → the nudge degrades to count-only.
        self.labels: dict[str, str] = {}
        # task_id → the description a person reads (the badge's text when the
        # page has no block for it); the label when the layer gives none.
        self.descriptions: dict[str, str] = {}
        self.workflow_tuids: set[str] = set()  # tool_use_ids of active Workflow tools
        # task_id → monotonic time of the agent's last sign of life (its spawn,
        # a line of its own on stdout, a tool call's hook, a Codex thread
        # event): the chat monitor stops waiting for an agent only after it
        # was silent for the background-work ceiling.
        self.last_seen: dict[str, float] = {}
        # Commands a sub-agent started that the CLI's last
        # ``background_tasks_changed`` snapshot still lists (their
        # ``parent_task_id`` names the agent). The sub-agent handles them
        # itself (the CLI starts it again under the same id when one ends,
        # then wakes the main agent), so they are no badge and no gate: the
        # monitor only keeps reading the session while one runs.
        self.owned_alive: set[str] = set()
        # The spawns that run in the background (Claude's ``is_backgrounded``,
        # every agent a Codex supervisor hands over): the history's running
        # list names these alone (a foreground agent ends inside its turn, a
        # terminal's Task call is the tailer's).
        self.background: set[str] = set()
        # The chat the session serves (the pump binds it at each turn start,
        # a monitor at its start): it names the chat, not the turn, so the
        # per-turn reset keeps it and a completion read mid-turn or between
        # turns still reaches the chat's viewers.
        self.chat_id: str = ""
        self._all_done_event = asyncio.Event()

    def register_spawn(self, task_id: str, tool_use_id: str,
                       label: str = "", description: str = "",
                       background: bool = False) -> None:
        """Record a subagent spawn (CLI ``task_started``, local_agent only)."""
        if not task_id:
            return
        self.spawned.add(task_id)
        if background:
            self.background.add(task_id)
        self.last_seen[task_id] = time.monotonic()
        if tool_use_id:
            self.task_to_tuid[task_id] = tool_use_id
        if label:
            self.labels[task_id] = label
        if description or label:
            self.descriptions[task_id] = description or label
        # Reconcile a SubagentStop that arrived before its task_started.
        if task_id in self.pending_stops:
            self.pending_stops.discard(task_id)
            self.completed.add(task_id)
        self._refresh()

    def mark_done(self, task_id: str, *, buffer: bool = False) -> bool:
        """Mark a subagent finished. Idempotent.

        Returns True only on the transition to completed (so callers emit the
        WS completion exactly once across the SubagentStop + task_notification
        paths). ``buffer=True`` (SubagentStop hook) parks an id whose
        ``task_started`` hasn't been parsed yet; ``buffer=False``
        (task_notification backup) ignores unknown ids — they're local_bash
        or noise, not tracked agents.
        """
        if not task_id or task_id in self.completed:
            return False
        if task_id in self.spawned:
            self.completed.add(task_id)
            self._refresh()
            return True
        if buffer:
            self.pending_stops.add(task_id)
        return False

    def mark_reviewed(self, task_ids) -> None:
        self.reviewed.update(t for t in task_ids if t in self.completed)

    def note_alive(self, task_id: str) -> None:
        """A sign of life from a still-running agent."""
        if task_id in self.spawned and task_id not in self.completed:
            self.last_seen[task_id] = time.monotonic()

    def task_for_tuid(self, tool_use_id: str) -> str:
        """The agent a spawning ``tool_use_id`` names ("" when unknown)."""
        if not tool_use_id:
            return ""
        for task_id, tuid in self.task_to_tuid.items():
            if tuid == tool_use_id:
                return task_id
        return ""

    def silent_since(self, task_id: str, floor: float) -> float:
        """When the agent last showed life, never earlier than ``floor`` (the
        moment a watcher began: a turn that read its lines itself leaves no
        stamp)."""
        return max(self.last_seen.get(task_id, floor), floor)

    def abandon(self, task_ids) -> list[str]:
        """Stop waiting for still-running agents: they count as finished and
        already reviewed, so no later cohort waits on them and no review
        names them. Returns the ids that were pending."""
        gone = [t for t in task_ids if t in self.spawned and t not in self.completed]
        self.completed.update(gone)
        self.reviewed.update(gone)
        self._refresh()
        return gone

    def description_for(self, task_id: str) -> str:
        return self.descriptions.get(task_id) or self.labels.get(task_id, "")

    @property
    def owed(self) -> set[str]:
        """Finished agents no review turn has named yet."""
        return self.completed - self.reviewed

    def tuid_for(self, task_id: str) -> str:
        """Resolve a task_id to its spawning tool_use_id (dashboard key)."""
        return self.task_to_tuid.get(task_id, "")

    def label_for(self, task_id: str) -> str:
        """Model-facing label for a tracked subagent ("" when never captured)."""
        return self.labels.get(task_id, "")

    @property
    def has_pending(self) -> bool:
        """True if any tracked subagent hasn't finished yet."""
        return bool(self.spawned - self.completed)

    @property
    def pending_count(self) -> int:
        return len(self.spawned - self.completed)

    def _refresh(self) -> None:
        # Fire only when agents WERE spawned and all of them have finished
        # (never on the vacuous empty-set case — the monitor waits on this).
        if self.spawned and self.spawned <= self.completed:
            self._all_done_event.set()
        else:
            self._all_done_event.clear()

    async def wait_all_done(self) -> None:
        """Block until every spawned subagent has finished."""
        await self._all_done_event.wait()

    def reset(self) -> None:
        """Reset per-turn state, but PRESERVE still-pending subagents.

        A background subagent can outlive the turn that spawned it (CLI
        ``run_in_background``; Codex background ``spawn_agent``). The CLI resets
        the registry at the start of every turn — so without preserving pending
        entries, a follow-up user turn fired *while a bg agent is still running*
        would wipe it, and the _bg_agent_monitor awaiting it would never see it
        finish (the "can't talk / lost nudge while bg runs" bug). Keep only the
        still-running agents; drop fully-resolved entries + this-turn foreground
        bookkeeping. Preserves the Event object so a monitor awaiting it across
        the reset isn't orphaned. (CLI never had cross-turn pending before, so
        preserving-pending is a no-op for the common case — only the talk-while-bg
        case changes.)"""
        pending = self.spawned - self.completed
        self.spawned = set(pending)         # keep only still-running agents
        self.completed = set()              # none of `pending` is completed by definition
        self.reviewed = set()
        self.task_to_tuid = {
            t: u for t, u in self.task_to_tuid.items() if t in pending
        }
        self.labels = {t: l for t, l in self.labels.items() if t in pending}
        self.descriptions = {t: d for t, d in self.descriptions.items() if t in pending}
        self.last_seen = {t: v for t, v in self.last_seen.items() if t in pending}
        self.background &= pending
        self.pending_stops.clear()          # a Stop with no task_started is stale across turns
        self.workflow_tuids.clear()
        self._refresh()                     # recompute all-done for the carried-over set


def get_subagent_registry(session_id: str) -> SubagentRegistry:
    """Get or create the subagent registry for a session."""
    reg = _subagent_registries.get(session_id)
    if reg is None:
        reg = SubagentRegistry()
        _subagent_registries[session_id] = reg
    return reg


def peek_subagent_registry(session_id: str) -> SubagentRegistry | None:
    """The registry if the session ever tracked a subagent, else None: a read
    for the reapers and the evictor, which must never create an entry."""
    return _subagent_registries.get(session_id)


def reset_subagent_registry(session_id: str) -> None:
    """Reset a session's subagent registry at the start of a new turn."""
    reg = _subagent_registries.get(session_id)
    if reg is not None:
        reg.reset()

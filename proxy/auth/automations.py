"""Who may act on a stored automation (a task, a trigger, a notification
definition), on a run or on a Notebook entry: one rule, asked by the routes that act and by the
flags a page's buttons read, so no button is offered that answers 403.

A row is a person's own (user scope), the agent's (agent scope) or, for a
notification alone, everyone's. A person's own row is theirs: a run goes as
its person, on their accounts, so nobody else runs, fires or edits it, an
admin included, and a personal run's chat is continued by its person alone
(``visibility.task_continue_refusal``). An app's approved button and a
template's update are doors of their own. What an admin may do to it from
the dashboard is ``ADMIN_ACTS``. An agent-scope row is a
manager's, or the editor's who made it, by their role now
(``roles.may_mutate_shared``).

Three facts stay at the callers: who may create one, who may see one
(``UserContext.sees_agent_automations``), and the reach of a task's route
(``api/tasks/task_access.require_task_act``). A session whose role was capped
acts at its cap (``effective_role``), and what it changes keeps the cap
(``auth/providers.work_cap``). Nothing here reads a store.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from auth import roles
from core.session.visibility import SCOPE_AGENT, SCOPE_USER

if TYPE_CHECKING:
    from auth.providers import UserContext

TASK = "task"
TRIGGER = "trigger"
NOTIFICATION = "notification"
RUN = "run"
# Always the agent's (agent scope), made by the person whose session posted
# it, or by nobody for a run of the agent itself.
NOTEBOOK_ENTRY = "Notebook entry"

# Run it, fire it, edit it, register a callback on it: the row acts, or acts
# differently from now on.
USE = "use"
# A pause taken back.
RESUME = "resume"
# Pause, delete, cancel.
STOP = "stop"
# Take a Notebook entry away.
REMOVE = "remove"

# The scope of a notification for everyone.
SCOPE_GLOBAL = "global"

# What a platform admin may do, at the dashboard, to a person's own row of
# any kind: never run, fire or edit it.
ADMIN_ACTS = frozenset({STOP, RESUME})
# The kinds an admin page lists with those buttons.
ADMIN_PAGES = frozenset({TASK, TRIGGER, NOTIFICATION})

# What a connection lets a session with no person do to an agent-scope task
# of an agent its own is wired to: any act on every one of them, or on those
# its own agent made there (``_wired_task``). A person's session follows the
# person's role there either way.
WIRED_EVERY = "every"
WIRED_MADE = "made"
WIRED_TASKS = WIRED_MADE


@dataclass(frozen=True)
class Row:
    """A stored row as the rule reads it: the agent it belongs to (""
    for a person's own notification), its scope, the person or the agent
    that made it, and the person a notification is aimed at."""

    agent: str
    scope: str
    created_by: str
    target: str = ""


def row_of(kind: str, stored: Mapping[str, Any]) -> Row:
    """A stored row of ``kind``. An empty scope is the agent's on a run (a
    run from before the column) and the person's on any other kind. A
    notification keeps its agent in ``target``. A row a template seeded
    (``community_template_item_slug``, which no request writes) has no target
    and names its agent in ``agent_slug``; any other row's ``agent_slug`` is
    where it came from, and no agent it tells."""
    scope = stored.get("scope") or (SCOPE_AGENT if kind == RUN else SCOPE_USER)
    created_by = stored.get("created_by") or ""
    if kind != NOTIFICATION:
        return Row(stored.get("agent") or "", scope, created_by)
    target = stored.get("target") or ""
    seeded = stored.get("agent_slug") if stored.get("community_template_item_slug") else ""
    agent = (target or seeded or "") if scope == SCOPE_AGENT else ""
    return Row(agent, scope, created_by, target)


def may(u: UserContext, kind: str, row: Row, act: str, *,
        reach: Collection[str] = frozenset()) -> bool:
    """Whether ``u`` may do ``act`` to the row (``refusal``)."""
    return not refusal(u, kind, row, act, reach=reach)


def refusal(u: UserContext, kind: str, row: Row, act: str, *,
            reach: Collection[str] = frozenset()) -> str:
    """Why ``u`` may not do ``act`` to the row, as one sentence, "" when
    they may. ``reach``: the agents beside its own on which a session
    changes tasks (its wired targets). In order: the master key may; an
    outside person may not; a session acts on its own agent (a run is held
    to it only where no person stands behind the session); a session with
    no person acts on agent-scope rows; a person's own row, an agent-scope
    row and a notification for everyone by the module's rule; a scope the
    vocabulary does not know is refused."""
    if u.is_service:
        return ""
    if u.is_external:
        return words(OUTSIDE, kind)
    if u.is_session:
        away = _other_agent(u, kind, row, reach)
        if away:
            return away
    if row.scope == SCOPE_USER:
        return _own_row(u, kind, row, act) if u.acting_sub is not None else words(NO_PERSON, kind)
    if row.scope == SCOPE_AGENT:
        if u.acting_sub is None:
            return ""
        role = u.effective_role(row.agent)
        if roles.may_mutate_shared(role, own=_own(u, row)):
            return ""
        return words(EDITOR_OWN if roles.can_edit(role) else BELOW_EDITOR, kind)
    if row.scope == SCOPE_GLOBAL and kind == NOTIFICATION:
        return "" if u.is_admin else words(ADMIN_ONLY, kind)
    return words(UNKNOWN_SCOPE, kind)


def _own(u: UserContext, row: Row) -> bool:
    return bool(row.created_by) and row.created_by == u.acting_sub


def _other_agent(u: UserContext, kind: str, row: Row, reach: Collection[str]) -> str:
    """A session's write stays on its own agent: the refusal when the row is
    another's. A person's own notification belongs to no agent, and a run a
    person's session may cancel is judged by the person's role alone (a
    worker it delegated runs on another agent)."""
    if u.agent and row.agent == u.agent:
        return ""
    if kind == TASK:
        if row.agent not in reach:
            return words(OTHER_AGENT, kind)
        return "" if u.acting_sub is not None or _wired_task(u, row) else words(NOT_MADE_HERE, kind)
    if kind == RUN:
        started = bool(u.agent) and row.created_by == u.agent
        return "" if u.acting_sub is not None or started else words(OTHER_AGENT, kind)
    if kind == NOTIFICATION and row.scope != SCOPE_AGENT:
        return ""
    return words(OTHER_AGENT, kind)


def _wired_task(u: UserContext, row: Row) -> bool:
    """Whether a session with no person acts on this task of a wired agent."""
    return WIRED_TASKS == WIRED_EVERY or (bool(u.agent) and row.created_by == u.agent)


def _own_row(u: UserContext, kind: str, row: Row, act: str) -> str:
    """The rule on a person's own row."""
    if _own(u, row):
        if act == USE and kind in (TASK, TRIGGER) and not u.can_access_agent(row.agent):
            return words(LOST_AGENT, kind)
        aimed_away = kind == NOTIFICATION and bool(row.target) and row.target != u.acting_sub
        if aimed_away and act != STOP and not u.is_admin:
            return words(AIMED_AWAY, kind)
        return ""
    if kind == NOTIFICATION and act in (STOP, RESUME) and u.acting_sub and row.target == u.acting_sub:
        return ""       # aimed at them: theirs to stop, whoever made it
    if act in ADMIN_ACTS and u.is_admin:
        if _at_the_dashboard(u):
            return ""
        if kind in ADMIN_PAGES:
            return words(ADMIN_PAGE, kind)
    return words(NOT_YOURS, kind)


def _at_the_dashboard(u: UserContext) -> bool:
    """A person in person: never an agent's session, an API key or the
    platform's own render."""
    return not (u.is_api_key or u.api_key_id or u.render_app)


OUTSIDE = "outside"
OTHER_AGENT = "other-agent"
NOT_MADE_HERE = "not-made-here"
NO_PERSON = "no-person"
NOT_YOURS = "not-yours"
ADMIN_PAGE = "admin-page"
LOST_AGENT = "lost-agent"
AIMED_AWAY = "aimed-away"
EDITOR_OWN = "editor-own"
BELOW_EDITOR = "below-editor"
ADMIN_ONLY = "admin-only"
UNKNOWN_SCOPE = "unknown-scope"

# What a person or an agent reads, by reason; ``{it}`` is the kind's noun.
_SENTENCES = {
    OUTSIDE: "An outside person cannot change a {it}.",
    OTHER_AGENT: "This session changes only its own agent's {it}s. To change another agent's, "
                 "delegate to it.",
    NOT_MADE_HERE: "This session changes another agent's {it}s only where its own agent made them. "
                   "To change this one, delegate to its agent.",
    NO_PERSON: "This session acts for no person, so it cannot change a person's own {it}.",
    NOT_YOURS: "This {it} is another person's own. Only they can do this.",
    ADMIN_PAGE: "This {it} is another person's own. An admin can pause, resume or delete it on the admin pages.",
    LOST_AGENT: "You no longer have access to this {it}'s agent.",
    AIMED_AWAY: "This {it} goes to somebody else. Only an admin can do this.",
    EDITOR_OWN: "An editor changes the {it}s they made. A manager of the agent changes any.",
    BELOW_EDITOR: "This {it} is the agent's. It takes the editor role or above on the agent.",
    ADMIN_ONLY: "This {it} goes to everyone. Only an admin can do this.",
    UNKNOWN_SCOPE: "This {it} has a scope the platform does not know.",
}

# The same of a run and of a Notebook entry, where their own words read right.
_OF_KIND = {
    RUN: {
        EDITOR_OWN: "An editor cancels the runs they started. A manager of the agent cancels any.",
    },
    NOTEBOOK_ENTRY: {
        OTHER_AGENT: "This session removes only its own agent's Notebook entries.",
        EDITOR_OWN: "You can remove only an entry your own sessions posted. "
                    "A manager of this agent can remove any.",
        BELOW_EDITOR: "This session's role is below editor, so it cannot remove Notebook entries.",
    },
}


def words(reason: str, kind: str) -> str:
    """The ladder's sentence for ``reason`` about ``kind``, which a caller
    that refuses before the ladder reads too."""
    said = _OF_KIND.get(kind, {}).get(reason) or _SENTENCES[reason]
    return said.format(it=kind)

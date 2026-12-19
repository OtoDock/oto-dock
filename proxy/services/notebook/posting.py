"""Who may post to the Notebook and who may remove an entry: the one floor
the posting route, the removal route and the prompt's posting paragraph
read, so a session is never told to post when the route would refuse it.

A session posts when its recorded role is editor or above (a person's role
on the agent, a user-scope task's creator's, a manager's for a run of the
agent itself) and the agent's mode offers the agent scope: an agent that
keeps each person's chats private has nothing its sessions may publish to
the agents around it. A check's judge only reads, an app's session and an
external caller never post. The route adds what only it can know: the
session is registered, belongs to the agent, and a person driving it still
holds the role now.

A session removes only where it may post, and of those entries one posted
with its own person behind it (decision 52's ladder, ``automations``): a
manager's session removes any. A run of the agent itself has no person
behind it and removes only an entry a run posted. An agent's sessions
remove at most ``entries.POSTS_PER_HOUR`` an hour (``db_notebook.soft_delete``).
The removal route asks ``removal_refusal`` once, then ``author_refusal`` for
the entry; the tool's read marks the entries the same two allow.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from auth import automations, roles
from core.session import session_kind
from core.session.visibility import SCOPE_AGENT
from services.notebook import entries
from storage.notebook import db_notebook

if TYPE_CHECKING:
    from auth.providers import UserContext

# Why a session may not post or remove, in the floor's order.
_OUTSIDE = "outside"
_JUDGE = "judge"
_APP = "app"
_UNREADABLE = "unreadable"
_PRIVATE = "private"
_BELOW_EDITOR = "below-editor"

PRIVATE_MODE = (
    "This agent keeps each person's chats private, so it cannot post to the "
    "Notebook."
)
BELOW_EDITOR = (
    "Only an editor or a manager of this agent can post to its Notebook. "
    "This session runs with a lower role."
)
JUDGE = "A check's judge only reads, so it cannot post to the Notebook."
APP_SESSION = "An app's session cannot post to the Notebook."
EXTERNAL = "This session cannot post to the Notebook."
UNREADABLE = "The Notebook cannot check this agent's settings now. Try again in a moment."

_POSTING = {
    _OUTSIDE: EXTERNAL, _JUDGE: JUDGE, _APP: APP_SESSION,
    _UNREADABLE: UNREADABLE, _PRIVATE: PRIVATE_MODE, _BELOW_EDITOR: BELOW_EDITOR,
}

REMOVAL_EXTERNAL = "This session cannot remove Notebook entries."
REMOVAL_BELOW_EDITOR = automations.words(automations.BELOW_EDITOR, automations.NOTEBOOK_ENTRY)
RUN_ONLY = "A run of the agent itself removes only an entry that a run of the agent posted."
NO_RECORD = "This session cannot remove Notebook entries. Start a new session and try again."
NO_SUCH_ENTRY = "This agent has no Notebook entry with this id to remove."
REMOVAL_LIMIT = (
    f"This agent removed {entries.POSTS_PER_HOUR} entries in the last hour. "
    "Remove again later."
)

_REMOVAL = {
    _OUTSIDE: REMOVAL_EXTERNAL,
    _JUDGE: "A check's judge only reads, so it cannot remove Notebook entries.",
    _APP: "An app's session cannot remove Notebook entries.",
    _UNREADABLE: UNREADABLE,
    _PRIVATE: (
        "This agent keeps each person's chats private, so its sessions cannot "
        "remove Notebook entries."
    ),
    _BELOW_EDITOR: REMOVAL_BELOW_EDITOR,
}


def removed_by(session_id: str, sub: str | None) -> str:
    """``deleted_by`` of an entry this session removes: which session, for
    which person ("" for a run)."""
    return f"{db_notebook.AGENT_REMOVAL}{session_id}:{sub or ''}"


def _offers_agent_scope(agent: str) -> bool:
    """Whether the agent's mode includes the shared scope, read from the
    agent row (never from a session's own copy of the scopes)."""
    from core.session.visibility import resolve_visibility
    return resolve_visibility(agent).mount_shared


def _floor(agent: str, *, role: str, read_only: bool, app: bool, external: bool) -> str | None:
    """The first reason this session may neither post nor remove, None when
    it passes. Fails closed when the agent's mode cannot be read."""
    if external:
        return _OUTSIDE
    if read_only:
        return _JUDGE
    if app:
        return _APP
    try:
        shared = _offers_agent_scope(agent)
    except Exception:  # noqa: BLE001 — an unreadable agent row never lets a session through
        return _UNREADABLE
    if not shared:
        return _PRIVATE
    if not roles.can_edit(role):
        return _BELOW_EDITOR
    return None


def posting_refusal(agent: str, *, role: str, read_only: bool = False,
                    client_type: str = "", external: bool = False) -> str | None:
    """The sentence that refuses this session's post, or None when it may
    post."""
    reason = _floor(agent, role=role, read_only=read_only,
                    app=session_kind.of(client_type) is session_kind.APP, external=external)
    return None if reason is None else _POSTING[reason]


def removal_refusal(u: UserContext, agent: str, *, role: str, read_only: bool = False,
                    app: bool = False, external: bool = False) -> str | None:
    """The sentence that refuses this session's removals, or None when it
    may remove (``author_refusal`` then says whose entry). The floor is the
    posting one with the removal's words, and a person driving the session
    holds the editor tier now."""
    reason = _floor(agent, role=role, read_only=read_only, app=app, external=external)
    if reason is None and u.acting_sub is not None and not u.can_edit_agent(agent):
        reason = _BELOW_EDITOR
    return None if reason is None else _REMOVAL[reason]


def author_refusal(u: UserContext, agent: str, entry: Mapping[str, Any]) -> str | None:
    """Whose entry a session past the floor removes. A run of the agent
    itself removes only an entry no person stands behind, though its
    recorded role is the manager tier: that role is the agent's own. A
    session with a person asks decision 52's ladder on an agent-scope row
    that person's sessions made: the manager tier removes any."""
    author = entry.get("author_sub") or ""
    if u.acting_sub is None:
        return RUN_ONLY if author else None
    row = automations.Row(agent=agent, scope=SCOPE_AGENT, created_by=author)
    return automations.refusal(u, automations.NOTEBOOK_ENTRY, row, automations.REMOVE) or None

"""Whether a picture of an app may be drawn as the person of a chat
(``screenshot_app(as_person=true)``, decision 56): only in a chat that one
person alone reads and drives, while the agent works there for that person.

``person_of_chat`` is the one answer. It asks the readers that own each fact,
in order, and each refusal is one sentence the agent reads. The turn's facts
are read on the loop, the rows off it.
"""

from __future__ import annotations

from dataclasses import dataclass

NOT_A_PERSON = "Pictures as a person are drawn only in a person's own chat."
BELOW_ROLE = "Pictures as a person are not drawn while you work below that person's role."
NOT_A_CHAT = "Pictures as a person are drawn only in a chat on the dashboard."
IN_A_MEETING = "Pictures as a person are not drawn in a meeting."
NOT_THEIR_CHAT = "Pictures as a person are drawn only in that person's own chat."
SHARED_CHAT = "Pictures as a person are not drawn in a chat other people read or drive."
NO_TURN = "Pictures as a person are drawn only while you work for that person in their chat."
ANOTHER_S_TURN = "Pictures as a person are not drawn while you work on what another person sent or set up."
A_KEY = "Pictures as a person are not drawn for a program that drives the chat."
AGENT_MACHINE = "Pictures as a person are not drawn on a computer set up for the agent."
NO_ACCESS = "That person cannot see this app now, so it is not drawn as them."


@dataclass(frozen=True)
class PersonOfChat:
    """The person a picture may be drawn as, and their chat."""

    sub: str
    chat: dict


async def person_of_chat(session_id: str, row: dict) -> PersonOfChat | str:
    """The chat's one person when the session ``session_id`` works for them
    in their own chat now and they may see the app ``row``, else the
    sentence of the first step that refuses."""
    from core.config import spender
    from core.session import key_rows, turn_holder
    from storage.pg import run_db
    found = await run_db(_their_chat, session_id)
    if isinstance(found, str):
        return found
    chat, owner = found
    # 6. A turn runs on the chat, nobody but its owner started, typed or
    # set up that turn, and the session serves its owner.
    now = turn_holder.live(chat)
    if now is None:
        return NO_TURN
    if {now.person or "", now.by, turn_holder.typist(chat.get("id") or "", session_id)} - {"", owner}:
        return ANOTHER_S_TURN
    facts = await run_db(spender.serving_facts, session_id, owner)
    if not spender.session_serves(session_id, chat, owner, facts):
        return NO_TURN
    # 7. No key drives it.
    if key_rows.drives(chat.get("id") or "", session_id):
        return A_KEY
    return await run_db(_may_be_drawn, session_id, chat, owner, row)


def _their_chat(session_id: str) -> tuple[dict, str] | str:
    """Steps 1 to 5: the session's own chat and its owner, or the sentence."""
    from core.session import external_identity, session_kind, session_state, visibility
    from services.phone import call_chats
    from storage import database as task_store

    # 1. A person's session at that person's own role: no press of an app,
    # no outside person, none built below its person's role (``role_cap``).
    ctx = session_state.get_session_security(session_id) if session_id else None
    if (ctx is None or getattr(ctx, "app_press", False) or external_identity.is_external_ctx(ctx)
            or not getattr(ctx, "username", "")):
        return NOT_A_PERSON
    if getattr(ctx, "role_cap", ""):
        return BELOW_ROLE
    # 2. A dashboard chat's session: no task, call, meeting, app or trigger.
    if session_kind.of(session_state.get_session_client_type(session_id)) is not session_kind.DASHBOARD:
        return NOT_A_CHAT
    # 3. No meeting's session (what ``resolve_hook_route`` reads).
    if session_state.get_meeting_session_info(session_id):
        return IN_A_MEETING
    # 4. One chat row names the session, a dashboard chat its person owns.
    ids = task_store.chat_ids_of_session(session_id)
    if len(ids) != 1:
        return NOT_A_CHAT
    chat = task_store.get_chat(ids[0]) or {}
    if task_store.get_active_meeting_for_chat(ids[0]):
        return IN_A_MEETING
    owner = str(chat.get("user_sub") or "")
    if not visibility.runs_as_chat(chat) or visibility.is_synthetic_owner(owner):
        return NOT_THEIR_CHAT
    if not owner or task_store.get_user_sub_by_username(ctx.username) != owner:
        return NOT_THEIR_CHAT
    # 5. No lane, no chat that hands over or is judged, no call in it.
    if (visibility.is_lane_chat(chat) or visibility.judged(chat) or visibility.hands_over(chat)
            or call_chats.holds(ids[0])):
        return SHARED_CHAT
    return chat, owner


def _may_be_drawn(session_id: str, chat: dict, owner: str, row: dict) -> PersonOfChat | str:
    """Steps 8 and 9: where the session runs, and the person's own rights
    read now from the store, never from the session's context."""
    from auth.providers import acting_role_of, user_context_for_sub
    from core import placement
    from core.session import session_state, visibility
    from services.apps import audience
    from storage import remote_store

    # 8. On the platform, or on the person's own computer.
    pl = getattr(session_state.get_session_security(session_id), "placement", None)
    kind = getattr(pl, "kind", placement.KIND_LOCAL)
    if kind == placement.KIND_ADMIN_REMOTE:
        return AGENT_MACHINE
    if kind == placement.KIND_USER_REMOTE:
        machine = remote_store.get_remote_machine(getattr(pl, "machine_id", "") or "")
        if placement.owner_of(machine) != owner:
            return AGENT_MACHINE
    # 9. The person may still drive the chat and see the app.
    role = acting_role_of(owner, chat.get("agent") or row.get("agent") or "")
    if visibility.drive_refusal(chat, owner, role):
        return NO_ACCESS
    person = user_context_for_sub(owner)
    if person is None or not audience.app_access(row, person):
        return NO_ACCESS
    return PersonOfChat(owner, chat)

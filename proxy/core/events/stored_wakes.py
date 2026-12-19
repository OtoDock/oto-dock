"""The chats holding a wake stored while another turn had them, and the store of one: the
marks a pump's end asks before it replays (``stream_pump.replay_noted_wakes``)."""

from auth import roles
from storage import database as task_store

#: Chats holding a wake stored while another turn had them: the next pump's
#: end on the chat replays it (``_replay_stored_wakes``), so a wake refused
#: by a phone, voice or meeting turn is not left for the next warmup.
_stored_wake_chats: set[str] = set()


def note_stored_wake(chat_id: str) -> None:
    """A wake was stored on ``chat_id``: its next pump end replays it."""
    _stored_wake_chats.add(chat_id)


def stored_wakes_noted() -> bool:
    """Whether any chat holds a wake stored in this process: the word a
    caller asks before a lookup it would otherwise spend on nothing."""
    return bool(_stored_wake_chats)


def take_stored_wake(chat_id: str) -> bool:
    """Whether ``chat_id`` held a stored wake, its mark taken: one replay
    takes it (a pump's end or the release of a session)."""
    if chat_id not in _stored_wake_chats:
        return False
    _stored_wake_chats.discard(chat_id)
    return True


def store_chat_wake(chat_id: str, prompt: str, person: str = "", *, by: str = "",
                    role: str = "") -> bool:
    """Store ``prompt`` as the chat's durable wake for ``person``, the person
    the chat's turn runs as, at their role on the chat's agent now; "" names
    no person, and then ``by`` (who created it) and ``role`` (the role it
    runs at) are kept with it; a person's never rises above a ``role`` handed
    in. The redelivery sweep runs a stored person's wake as them. True when
    stored. Synchronous: call it on the DB executor or the chat's writer
    lane."""
    if person:
        from auth.providers import acting_role_of
        agent = (task_store.get_chat(chat_id) or {}).get("agent") or ""
        role = roles.capped(acting_role_of(person, agent), role) if role else acting_role_of(person, agent)
    stored = bool(task_store.append_pending_delegate_wake(
        chat_id, prompt, person=person, role=role, by=by))
    if stored:
        note_stored_wake(chat_id)
    return stored

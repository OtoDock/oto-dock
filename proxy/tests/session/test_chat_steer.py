"""Words into a chat's turn, typed or spoken (``core/events/chat_steer.py``):
one door asked for every message, read at each, one steer into the turn's
own session, and one hand-over that steers or keeps the words waiting."""

import asyncio
from types import SimpleNamespace

import pytest

from auth import roles
from core.events import chat_steer, input_queue
from core.events.common_events import TurnInput
from core.events.stream_pump import _active_pumps
from core.session import session_kind, session_state
from core.session.visibility import shared_chat_owner
from storage import database as task_store
from storage.agents import agent_store

TEAM, DESK = "cs-team", "cs-desk"
ANA, BEN, ROOT = "local:cs-ana", "local:cs-ben", "local:cs-root"


@pytest.fixture
def people(temp_db):
    agent_store.create_agent(TEAM, "Team Desk", default_scope="user", collaborative=True)
    agent_store.create_agent(DESK, "Shared Desk", default_scope="agent", collaborative=False)
    task_store.upsert_user(ANA, "ana@x.test", "Ana", "member")
    task_store.upsert_user(BEN, "ben@x.test", "Ben", "member")
    task_store.upsert_user(ROOT, "root@x.test", "Root", "admin")
    for agent in (TEAM, DESK):
        task_store.add_user_agent(ANA, agent, roles.EDITOR, ROOT)
        task_store.add_user_agent(BEN, agent, roles.EDITOR, ROOT)
    yield
    _active_pumps.clear()
    input_queue._registry.clear()
    input_queue._deleting.clear()


def _hand(sub: str, spoken: bool) -> chat_steer.Hand:
    return chat_steer.Hand(sub=sub, spoken=spoken, told=SimpleNamespace(told_of_work=None))


def _door(cid: str, hand: chat_steer.Hand):
    return asyncio.run(chat_steer.door(cid, hand))


@pytest.mark.parametrize("spoken", [False, True])
def test_typed_and_spoken_words_ask_one_door(people, spoken):
    """The same answer for a typed and a spoken message, read at each: a
    member may drive the agent's shared chat, and once removed from the
    agent their next words are refused as a person who lost the chat, in
    their own chat there too (a person with no place on an agent opens none
    of its chats); a deleted chat refuses everyone. Spoken words hear the
    short line."""
    shared = "cs-pool"
    task_store.create_chat(shared, shared_chat_owner(DESK), DESK, "default")
    task_store.create_chat("cs-own", ANA, TEAM, "default")
    assert _door(shared, _hand(ANA, spoken)) is None
    task_store.set_user_agents(ANA, [TEAM], ROOT)
    lost = _door(shared, _hand(ANA, spoken))
    assert (lost.sentence, lost.say, lost.lost) == (chat_steer.ACCESS_DENIED, chat_steer.SPOKEN_REFUSED, True)
    assert _door("cs-own", _hand(ANA, spoken)) is None
    task_store.set_user_agents(ANA, [], ROOT)
    own = _door("cs-own", _hand(ANA, spoken))
    assert (own.sentence, own.say, own.lost) == (chat_steer.ACCESS_DENIED, chat_steer.SPOKEN_REFUSED, True)
    input_queue.mark_deleting("cs-own")
    gone = _door("cs-own", _hand(BEN, spoken))
    assert (gone.sentence, gone.say) == (chat_steer.DELETED, chat_steer.DELETED)


def test_a_task_run_whose_run_is_gone_refuses_its_words(people):
    cid = "task-cs-gone"
    task_store.create_chat(cid, ANA, TEAM, "default")
    refusal = _door(cid, _hand(ANA, True))
    assert (refusal.sentence, refusal.say, refusal.lost) == (
        chat_steer.RUN_NOT_FOUND, chat_steer.SPOKEN_REFUSED, False)


def test_another_persons_turn_on_a_shared_chat_refuses_with_its_line(people, monkeypatch):
    """Ben's turn runs on the agent's shared chat: Ana's words are refused,
    the page gets whose turn it is and the speaker hears it in words."""
    from auth.path_policy import SecurityContext
    cid = "cs-shared"
    task_store.create_chat(cid, shared_chat_owner(DESK), DESK, "default")
    session_state.set_session_mode("cs-sid-ben", "default")
    session_state.set_session_security("cs-sid-ben", SecurityContext(
        role=roles.EDITOR, username=task_store.get_username_by_sub(BEN) or "", agent=DESK, is_admin_agent=False))
    _active_pumps[cid] = SimpleNamespace(is_done=False, session_id="cs-sid-ben", chat_id=cid,
                                         source_type="chat", convener=None)
    typed = _door(cid, _hand(ANA, False))
    spoken = _door(cid, _hand(ANA, True))
    assert typed.sentence == spoken.sentence and "is working in this chat" in typed.sentence
    assert spoken.say.endswith("then say it again.") and typed.turn_for
    assert _door(cid, _hand(BEN, True)) is None


def test_a_call_asks_only_whether_its_person_may_still_open_the_chat(people):
    """A call's own words pass; a call that acts for a person is refused,
    with the line's words, once that person may no longer open the chat
    (removed from a Shared-only agent whose chat the line writes in)."""
    cid = "cs-call"
    task_store.create_chat(cid, shared_chat_owner(DESK), DESK, "default")
    pump = object()
    assert _door(cid, chat_steer.Hand(call=pump, spoken=True)) is None
    assert _door(cid, chat_steer.Hand(call=pump, sub=ANA, spoken=True)) is None
    task_store.set_user_agents(ANA, [TEAM], ROOT)
    refusal = _door(cid, chat_steer.Hand(call=pump, sub=ANA, spoken=True))
    assert (refusal.say, refusal.lost) == (chat_steer.LINE_GONE, True)
    assert _door(cid, chat_steer.Hand(call=pump, spoken=True)) is None


class _Layer:
    """Holds the sessions it is told of; records what reached its steer."""

    def __init__(self, sids, *, steers=True):
        self.sids, self.steers, self.steered = set(sids), steers, []

    def owns_session(self, sid):
        return sid in self.sids

    def capabilities_for(self, _sid):
        return SimpleNamespace(behaviour=SimpleNamespace(supports_steer=True, attach_images_inline=False))

    async def steer(self, sid, text):
        self.steered.append((sid, text))
        return self.steers


def _running(cid: str, sid: str, *, source_type=session_kind.DASHBOARD.source_type):
    pump = SimpleNamespace(is_done=False, session_id=sid, chat_id=cid, source_type=source_type,
                           stop_and_send=None, message_queue=[],
                           record_steer=lambda qi: True)
    _active_pumps[cid] = pump
    return pump


def test_the_steer_goes_into_the_turns_own_session(people):
    """The connection holds another session of the chat (an attach viewer):
    the words go to the session the running turn uses, on its layer."""
    task_store.create_chat("cs-steer", ANA, TEAM, "default")
    pump = _running("cs-steer", "s-turn")
    layer = _Layer({"s-turn", "s-viewer"})
    hand = chat_steer.Hand(sub=ANA, layer=layer, conn=SimpleNamespace(session_id="s-viewer"))
    assert asyncio.run(chat_steer.steer_into(pump, hand, TurnInput("go on"), lane=False)) is True
    assert layer.steered == [("s-turn", "go on")]
    # A layer that does not hold the turn's session is never asked.
    other = _Layer({"s-viewer"})
    assert asyncio.run(chat_steer.steer_into(
        pump, chat_steer.Hand(sub=ANA, layer=other), TurnInput("go on"), lane=False)) is False
    assert other.steered == []


def test_a_lane_in_an_unattended_mode_takes_a_steer(people):
    """A delegated lane's running turn, in a mode no person picks, takes its
    person's words (read as a lane); a wake's turn of nobody takes none."""
    task_store.create_chat("cs-lane", ANA, TEAM, "default")
    pump = _running("cs-lane", "s-lane")
    session_state.set_session_mode("s-lane", "auto")
    hand = chat_steer.Hand(sub=ANA, layer=_Layer({"s-lane"}))
    assert chat_steer.steerable(pump, TurnInput("x"), hand, lane=True) is True
    assert chat_steer.steerable(pump, TurnInput("x"), hand, lane=False) is False


def _codex_on_its_machine(sid: str, model: str, sign_in: bool | None = None):
    """The remote placement holding one headless Codex session."""
    import time

    from core.layers.codex.remote import CodexRemoteState
    from core.layers.codex.translator import CodexEventTranslator
    from core.remote.remote_execution import RemoteExecutionLayer
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    layer._sessions = {sid: SimpleNamespace(
        session_id=sid, execution_path="codex-cli", machine_id="m-1", agent_name=TEAM,
        model=model, turn_active=True, last_event_at=time.monotonic(), files_synced=False,
        engine_state=CodexRemoteState(translator=CodexEventTranslator(model=model),
                                      chatgpt_sign_in=sign_in))}
    layer._cm = SimpleNamespace(send_command=None)
    return layer


def _voice_note(**marks) -> TurnInput:
    return TurnInput("listen", files=[{
        "path": "users/ana/workspace/uploads/files/note.mp3", "name": "note.mp3",
        "sound": {"bytes": 900, "seconds": 12.0, "video": False, **marks}}])


def test_a_codex_steer_with_a_recording_waits_for_the_next_reply(people):
    """On a session that listens, a message with a recording is not steered
    into the running reply (``turn/steer`` takes no sound): it waits, and
    the next reply's send hears it or tells why not. Any other file, a model
    that does not listen, or a sign-in read as an API key steers as before."""
    task_store.create_chat("cs-sound", ANA, TEAM, "default")
    pump = _running("cs-sound", "s-codex")
    hand = chat_steer.Hand(sub=ANA, layer=_codex_on_its_machine("s-codex", "gpt-6.3-astra"))
    assert chat_steer.steerable(pump, _voice_note(), hand, lane=False) is False
    assert chat_steer.steerable(pump, _voice_note(seconds=4000.0), hand, lane=False) is False
    assert asyncio.run(chat_steer.steer_into(pump, hand, _voice_note(), lane=False)) is False
    doc = TurnInput("read", files=[{"path": "users/ana/workspace/uploads/files/a.txt", "name": "a.txt"}])
    assert chat_steer.steerable(pump, doc, hand, lane=False) is True
    assert chat_steer.steerable(pump, TurnInput("x"), hand, lane=False) is True
    for layer in (_codex_on_its_machine("s-codex", "gpt-6.2-sol"),
                  _codex_on_its_machine("s-codex", "gpt-6.3-astra", sign_in=False)):
        assert chat_steer.steerable(pump, _voice_note(), chat_steer.Hand(sub=ANA, layer=layer),
                                    lane=False) is True


def test_a_wake_never_steers_into_a_call(people):
    """The call's pump kind takes no steer from anyone but the call itself."""
    pump = _running("cs-callpump", "s-call", source_type=session_kind.PHONE.source_type)
    layer = _Layer({"s-call"})
    assert chat_steer.steerable(pump, TurnInput("x"), chat_steer.Hand(sub=ANA, layer=layer), lane=False) is False
    assert chat_steer.steerable(pump, TurnInput("x"), chat_steer.Hand(call=pump, layer=layer), lane=False) is True
    assert chat_steer.steerable(pump, TurnInput("x"), chat_steer.Hand(call=object(), layer=layer), lane=False) is False


@pytest.mark.parametrize("spoken", [False, True])
def test_a_full_queue_is_answered_in_words_for_its_road(people, spoken):
    """Past the chat's 64 waiting messages the words are refused, the typed
    sentence for a typed message and the spoken one for spoken words."""
    task_store.create_chat("cs-full", ANA, TEAM, "default")
    pump = _running("cs-full", "s-full")

    async def scenario():
        q = await input_queue.loaded("cs-full")
        for n in range(input_queue.CAP):
            await q.add(f"q-{n}", BEN, TurnInput(f"m{n}"))

        async def prepare():
            return TurnInput("one more", spoken=spoken)
        return await chat_steer.hand_over(pump, _hand(ANA, spoken), prepare)
    answer = asyncio.run(scenario())
    assert answer.outcome == chat_steer.FULL
    assert (answer.sentence, answer.say) == (chat_steer.FULL_TYPED, chat_steer.FULL_SPOKEN)


def test_spoken_words_never_end_a_turn_early(people):
    """Waiting spoken words never fire the typed road's stop-and-send."""
    pump = _running("cs-sas", "s-sas")
    pump.stop_and_send = {"fired": False, "note": False}
    chat_steer.stop_and_send(pump, chat_steer.Hand(sub=ANA, spoken=True, layer=_Layer({"s-sas"})))
    assert pump.stop_and_send["fired"] is False


def test_the_note_says_what_was_heard():
    assert chat_steer.heard_note(None, False) == ""
    assert chat_steer.heard_note(None, True) == (
        "[The user interrupted your previous spoken reply — they did not hear the rest.]")
    assert chat_steer.heard_note(42, False) == (
        "[The user interrupted your previous spoken reply; they heard only the first 42 characters"
        " — they did not hear the rest.]")

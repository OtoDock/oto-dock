"""A turn the platform takes back from its machine after a restart runs as
typed by whoever typed it before the cut: the open-turn row keeps the
typist (``open_turns.take_record``), and the replay's pump names it
(``run_readopt._recover_session_turn``), so a side chat the replayed turn
delegates is attended only when a person typed that turn."""

import uuid

import pytest

from core.events import chat_writer, stream_pump
from core.events.common_events import DONE, TEXT, CommonEvent
from services.scheduler import cut_turns, run_readopt
from storage import database as task_store
from storage.chat import cut_records, open_turns


class _Layer:
    """The machine still holds the turn: the replay's first event is text."""

    def __init__(self, chat_id: str):
        self.chat_id = chat_id
        self.typists: list[str] = []

    async def adopt_session(self, **kw):
        self.typists.append(stream_pump._active_pumps[self.chat_id].typed_by)
        yield CommonEvent(type=TEXT, data={"content": "the rest of the answer"})
        yield CommonEvent(type=DONE, data={})


@pytest.mark.asyncio
@pytest.mark.parametrize("typist", ["user-ana", ""], ids=["typed", "a-results-turn"])
async def test_a_turn_taken_back_runs_as_typed_by_who_typed_it(temp_db, monkeypatch, typist):
    import core.session.session_manager as sm
    from services import title_generator
    from services.knowledge import library_projector

    async def _no_title(*a, **kw):
        return None
    monkeypatch.setattr(title_generator, "request_chat_title", _no_title)
    monkeypatch.setattr(library_projector, "schedule_reconcile_for_agent", lambda agent: None)
    chat_id, sid = f"rt-{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    task_store.create_chat(chat_id, "user-ana", "pa")
    task_store.update_chat(chat_id, session_id=sid)
    open_turns.open_turn(chat_id, "tok", sid, kind="dashboard", person="user-ana",
                         machine_id="machine-1", typist=typist)
    record = cut_records.copy_open(open_turns.get_open(chat_id), cause=cut_records.CAUSE_CRASH,
                                   state=cut_records.WAITING)
    cut_turns._park(record, "tok")
    entry = cut_turns.claim(sid)
    layer = _Layer(chat_id)
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    try:
        await run_readopt._recover_session("machine-1", sid, {"session_id": sid}, run_id=None,
                                           chat_id=chat_id, agent="pa", cut=entry)
        await chat_writer.drain(chat_id, timeout=5)
    finally:
        stream_pump._active_pumps.pop(chat_id, None)
        cut_turns._parked.clear()
    assert layer.typists == [typist]
    assert cut_records.get(record["id"])["state"] == cut_records.LEFT

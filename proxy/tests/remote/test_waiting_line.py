"""The line a chat gets when its cut turn has waited a while for its machine.

A machine its version keeps out of its sign-in, or one still in its update,
cannot report: its chats' line ends with the sentence that says what keeps
it out (``machine_away.away_sentence``), not with a send that could not start
there either.
"""

from __future__ import annotations

import json

import pytest

from services.remote import machine_away
from services.scheduler import cut_turns
from storage import database as task_store, remote_store
from storage.chat import open_turns
from tests.remote.test_run_recovery import (  # noqa: F401  (a fixture)
    _clean_parked,
    _mk_remote_run,
)

_SEND_NOW = "Send a message to continue now."


def _waiting(chat_id: str) -> list[str]:
    return [json.loads(r["event_data"])["message"] for r in task_store.get_chat_messages(chat_id)
            if r.get("event_type") == "system"
            and json.loads(r["event_data"]).get("subtype") == "turn_waiting"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("plaintext", "ending"), [
    (False, "Ann laptop needs an update. Ask an admin to update it."),
    (True, "Ann laptop needs an update. Run the OtoDock installer on it again."),
    (None, _SEND_NOW),
])
async def test_the_line_of_a_machine_below_the_floor_ends_with_its_refusal(temp_db, plaintext, ending):
    remote_store.create_remote_machine(machine_id="machine-1", name="Ann laptop", registered_by="u-ann",
                                       pairing_scope="user")
    _, chat_id, sid = _mk_remote_run(temp_db)
    open_turns.open_turn(chat_id, "tok-cut", sid, kind="dashboard")
    cut_turns.record_at_boot(clean_stop=False, catches_up=True)
    if plaintext is not None:
        machine_away.note_refused("machine-1", "0.5.100", plaintext=plaintext)
    try:
        cut_turns._parked[sid]["since"] -= cut_turns.WAITING_LINE_S + 1
        await cut_turns.tell_waiting()
        assert cut_turns.WAITING_LINE.endswith(_SEND_NOW)
        assert _waiting(chat_id) == [cut_turns.WAITING_LINE[: -len(_SEND_NOW)] + ending]
    finally:
        machine_away.clear_refused("machine-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("held", "taken_up", "ending"), [
    ("plaintext", False, "Ann laptop needs an update. Run the OtoDock installer on it again, "
                         "then send a message to continue."),
    ("update", True, "Ann laptop is finishing its update."),
    ("update", False, "Ann laptop is finishing its update. Send a message to continue once it is back."),
])
async def test_the_line_says_what_its_person_does_while_the_machine_is_kept_out(
        temp_db, monkeypatch, held, taken_up, ending):
    """Nobody tried anything yet: the line never says to try again. Where
    the turn goes on by itself once its machine reports, the line stops at
    what keeps the machine out; where it does not, it says to send a
    message then."""
    remote_store.create_remote_machine(machine_id="machine-1", name="Ann laptop", registered_by="u-ann",
                                       pairing_scope="user")
    if held == "plaintext":
        machine_away.note_refused("machine-1", "0.5.100", plaintext=True)
    else:
        monkeypatch.setattr(machine_away, "held_out", lambda _mid: True)
        monkeypatch.setattr(machine_away, "finishing_update", lambda _mid: True)
    line = cut_turns.WAITING_LINE if taken_up else cut_turns.WAITING_LINE_NOT_TAKEN_UP
    try:
        said = await cut_turns._held_out_ending(line, "machine-1")
    finally:
        machine_away.clear_refused("machine-1")
    assert said == line[: -len(_SEND_NOW)] + ending and "try again" not in said.lower()

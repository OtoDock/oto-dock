"""A paired computer's failed connection, said in one plain sentence.

An engine on a paired computer that cannot connect says so in its own words
(Claude Code's ``Connection refused``, with its guess at a firewall) and only
after its own retries, minutes later; a turn whose computer's OtoDock program
stopped answering goes silent. Every remote turn's ending passes here
(``remote_turn``, ``remote_resume``, a terminal's forwarded lines):

* The engine's own failed connection names the computer and the AI provider
  (``turn_ending.NO_CONNECTION``): its requests to the provider do not pass
  OtoDock's program, so its sentence never says the program did not answer.
* A silent turn while OtoDock's program there reports its link or its exit's
  listener down (``program_down``) says the program did not answer
  (``turn_ending.PROGRAM_SILENT``).
* The engine's failed connections in a row (``Failures``, an answer from the
  provider or a new request's first try starts a new run) end the turn early:
  at the second while the program reports down, else once they have lasted
  ``FAILING_FOR_S``. A loss of a second or two is ridden out by the engine's
  own retries.

A compute machine's endings and frames pass unchanged.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time

from core.events import turn_ending
from core.events.common_events import ERROR, SYSTEM, CommonEvent

logger = logging.getLogger("otodock.remote")

#: How long the engine's failed connections in a row may last, from the
#: first, before the turn ends while OtoDock's program on the computer
#: answers. Claude Code's own retries go on for about two and a half minutes.
FAILING_FOR_S = 30.0
#: While the program reports its link or its exit down, the failed try that
#: ends the turn at once.
FAILED_IN_A_ROW = 2

_now = time.monotonic


@dataclasses.dataclass
class Failures:
    """One turn's run of the engine's failed connections: when its first
    came and how many came with no answer between."""
    since: float = 0.0
    count: int = 0

    def note(self, data: dict) -> bool:
        """Read one ``api_retry`` frame; whether it was a failed connection
        (no HTTP answer and no slow answer waited on). An HTTP answer ends
        the run, and a request's first try starts a new one."""
        attempt = data.get("attempt")
        if data.get("error_status") is not None:
            self.count = 0
            return False
        if "no_response" in data:
            return False
        if self.count == 0 or attempt == 1:
            self.since, self.count = _now(), 0
        self.count += 1
        return True

    def answered(self) -> None:
        """The provider answered: the run ends."""
        self.count = 0


def program_down(cm, machine_id: str) -> bool:
    """Whether OtoDock's program on the computer reports its local link down
    or its exit's listener not answering. A computer that runs no exit by
    design (its reason reported, no listener) is not down."""
    if not cm.tunnel_ok(machine_id):
        return True
    port, ok = cm.exit_state(machine_id)
    return bool(port) and not ok


def _name(machine_id: str) -> str:
    from services.remote import machine_away
    from storage import remote_store
    row = remote_store.get_remote_machine(machine_id) or {}
    return machine_away.label_inside(str(row.get("name") or "").strip())


async def on_computer(cm, machine_id: str, ending: turn_ending.TurnEnding, *,
                      failed: bool = False) -> turn_ending.TurnEnding:
    """The ending a person reads for a turn on a paired computer: the
    engine's no-connection error (``failed``: its failed connections in a
    row) names the computer and the provider, a silent turn while OtoDock's
    program there reports down names the program; any other ending, and
    every ending on a compute machine, as it is."""
    if not machine_id or cm.is_compute(machine_id):
        return ending
    said = ending.reason == turn_ending.ERROR and (failed or turn_ending.is_no_connection_text(ending.detail))
    silent = ending.reason == turn_ending.SILENT and program_down(cm, machine_id)
    if not said and not silent:
        return ending
    name = await asyncio.to_thread(_name, machine_id)
    logger.warning("remote %s: %s: %s", machine_id[:8],
                   "the engine could not connect" if said else "silent while OtoDock's program is down",
                   ending.detail[:200])
    return dataclasses.replace(ending, computer=name, program_down=silent)


async def read_event(cm, machine_id: str, event: CommonEvent,
                     failures: Failures) -> tuple[CommonEvent, turn_ending.TurnEnding | None, bool]:
    """A remote turn's event as the person reads it, for the live turn and
    a replayed one alike, ``failures`` the turn's own run: the event (an
    ending told in the computer's sentence), its typed ending, and whether
    the turn ends at once on it (its failed connections: the engine's
    process is to be ended)."""
    if event.type == ERROR:
        ending = turn_ending.from_dict(event.data.get("ending"))
        if ending is None:
            return event, None, False
        said = await on_computer(cm, machine_id, ending)
        if said is ending:
            return event, ending, False
        return CommonEvent(type=ERROR, data={**event.data, "message": said.line(),
                                             "ending": said.as_dict()}), said, False
    if event.type != SYSTEM:
        failures.answered()
        return event, None, False
    if event.data.get("subtype") != "api_retry" or not machine_id or cm.is_compute(machine_id):
        return event, None, False
    if not failures.note(event.data):
        return event, None, False
    lasted = _now() - failures.since
    if lasted < FAILING_FOR_S and not (failures.count >= FAILED_IN_A_ROW and program_down(cm, machine_id)):
        return event, None, False
    failed = await on_computer(cm, machine_id, turn_ending.TurnEnding(
        reason=turn_ending.ERROR, detail=f"{failures.count} failed connections in {int(lasted)} s"), failed=True)
    return CommonEvent(type=ERROR, data={"message": failed.line(), "ending": failed.as_dict()}), failed, True

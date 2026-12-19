"""The mark of a delivery's take, and the stored records its ladder carries:
read by the delivery (``delivery._wake_with``, ``_redeliver_group``), the
rungs that take a wake (``lanes._run_echo_turn_pumped``, a terminal a wake
starts in ``wake_session``) and the rebuild's keep, none of which imports
another for them."""

import contextvars

#: Marked when a delivery's wake is taken, with no await before the take:
#: by the echo pump that runs its turn as it registers, by a terminal that
#: took the typed wake, by the rebuild's keep as it stores, and by the
#: ladder's outcome hook. A delivery cancelled before any of them puts its
#: record back.
_rung_took: contextvars.ContextVar[list | None] = contextvars.ContextVar("rung_took", default=None)


def _took() -> None:
    marks = _rung_took.get()
    if marks is not None:
        marks.append(True)


#: The stored records a delivery's ladder carries (``_wake_with``,
#: ``_redeliver_group``): the echo pump that runs their turn takes them as
#: it registers (``take_carried``, ``lanes._run_echo_turn_pumped``) and the
#: delivery's take is marked then, so from that moment they are the pump's
#: to put back while its prompt was not sent.
_carrying: contextvars.ContextVar[dict | None] = contextvars.ContextVar("carrying", default=None)


def take_carried() -> list[dict]:
    """The records the delivery in flight carries, once: the pump that takes
    them owns them."""
    held = _carrying.get()
    if not held:
        return []
    records, held["records"] = held.get("records") or [], []
    return records

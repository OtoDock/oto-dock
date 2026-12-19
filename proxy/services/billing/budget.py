"""Whether a turn may spend: the one verdict on whoever pays for it.

Two ceilings stand before a turn. The limit in dollars: a person's
(``usage_service.check_user_limit``) when their accounts or their borrowed
credentials pay, the agent's (``check_agent_limit``) when the subscriptions
shared with agents do. And the cap on the pool of accounts the turn would
draw on, per engine (``pool_caps``): the person's own pool, or the platform's.
A reached cap that says "continue" lets the turn go on when a key is there to
continue on (``subscription_pool.cap_continue_available``).

A door hands in who pays (``core/config/spender.py``, whose own refusal comes
first and is no question of budget), the engine the turn runs on and who
typed the turn, and words the answer itself: a frame, a sentence, a row. A
person who typed a turn that someone else pays is read too, their own limit
and their own pool, as a send reads its sender; the stricter answer stands
and names whose reading it is. A reading that fails never holds a turn.

A limit stops new work from starting: a person's message, a new task run, a
new lane. Work under way never asks it: a wake (a result, a check back, a
scheduled continuation), a cut turn the platform continues, a run it reopens.

Not asked here: a spawn's own cap (``pool_acquire``, which drops the sign-ins
and takes a key) and why a spawn found no account (``pool_gates``).

Synchronous: the callers run it on the DB executor.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from auth import roles
from services.billing import pool_caps, usage_service
from services.engines import subscription_pool
from storage import database as task_store

logger = logging.getLogger("otodock.billing")

# What stops a turn (``Verdict.stopped_by``).
LIMIT = "limit"
CAP = "cap"


def _unread(payer: str | None) -> dict[str, Any]:
    """The limit's answer when it was not read: nothing set, nothing used, in
    the shape of the reader (a person's own budget is ``periods.self``)."""
    periods: dict[str, Any] = {"monthly": None, "weekly": None}
    if payer:
        periods["self"] = {"monthly": None, "weekly": None}
    return {"allowed": True, "warning": False, "periods": periods}


@dataclass(frozen=True)
class Verdict:
    """The answer for one turn. ``payer`` is the person who pays, None the
    shared subscriptions. ``reader`` is whose ceilings ``limit`` and ``cap``
    are: the payer's, or the typist's own when their reading is the stricter
    (a card carries that person's numbers). ``limit`` is ``usage_service``'s
    answer (its ``periods`` are what the frames carry), ``cap`` the pool's
    reading, None when it was not read: a reached limit stops first, no
    engine was named, or the reading failed."""

    payer: str | None
    agent: str
    engine: str
    limit: dict[str, Any]
    cap: pool_caps.CapStatus | None
    stopped_by: str
    continues: bool
    reader: str | None

    @property
    def allowed(self) -> bool:
        return not self.stopped_by

    @property
    def limit_warning(self) -> bool:
        return bool(self.limit.get("warning"))

    @property
    def cap_warning(self) -> bool:
        """The cap is near, or reached by a turn that goes on with a key."""
        return self.cap is not None and (self.continues or (self.cap.allowed and self.cap.warning))


def verdict(payer: str | None, *, agent: str, engine: str, typist: str | None) -> Verdict:
    """Whether a turn that ``payer`` pays (None: the shared subscriptions, for
    ``agent``) may run on ``engine``. ``typist`` is the person who typed the
    turn, None for one nobody typed (a scheduled run): every door names it.
    A typist who is not the payer is read too: a stop of either stands, the
    payer's first; with none, a warning of either, the payer's first; else
    the payer's answer."""
    paid = _verdict(payer, payer, agent, engine)
    if typist is None or typist == payer or not paid.allowed:
        return paid
    own = _verdict(payer, typist, agent, engine)
    if not own.allowed:
        return own
    if not (paid.limit_warning or paid.cap_warning) and (own.limit_warning or own.cap_warning):
        return own
    return paid


def _verdict(payer: str | None, reader: str | None, agent: str, engine: str) -> Verdict:
    """The ceilings of ``reader`` (None: the agent's limit and the shared
    pool), as the answer for a turn ``payer`` pays."""
    limit = _limit(reader, agent)
    if not limit["allowed"]:
        return Verdict(payer, agent, engine, limit, None, LIMIT, False, reader)
    cap = _cap(reader, engine)
    if cap is None or cap.allowed:
        return Verdict(payer, agent, engine, limit, cap, "", False, reader)
    if cap.on_reached != pool_caps.CONTINUE:
        return Verdict(payer, agent, engine, limit, cap, CAP, False, reader)
    key = _key_to_continue(reader, engine)
    if key is None:
        return Verdict(payer, agent, engine, limit, None, "", False, reader)
    return Verdict(payer, agent, engine, limit, cap, "" if key else CAP, key, reader)


def _limit(payer: str | None, agent: str) -> dict[str, Any]:
    """The person's limit, by the platform role their row holds now, else
    the agent's."""
    try:
        if payer:
            person = task_store.get_user(payer) or {}
            return usage_service.check_user_limit(payer, person.get("role") or roles.MEMBER)
        return usage_service.check_agent_limit(agent) if agent else _unread(None)
    except Exception:  # noqa: BLE001  # a limit that cannot be read never holds a turn
        logger.warning("the usage limit of %s could not be read, the turn goes on",
                       "the payer" if payer else agent, exc_info=True)
        return _unread(payer)


def _cap(payer: str | None, engine: str) -> pool_caps.CapStatus | None:
    if not engine:
        return None
    try:
        return pool_caps.evaluate("user" if payer else "platform", payer or "", engine)
    except Exception:  # noqa: BLE001  # a cap that cannot be read never holds a turn
        logger.warning("the pool cap on %s could not be read, the turn goes on", engine, exc_info=True)
        return None


def _key_to_continue(payer: str | None, engine: str) -> bool | None:
    """Whether a key is there to go on with; None when that cannot be read."""
    try:
        return subscription_pool.cap_continue_available(engine, payer)
    except Exception:  # noqa: BLE001  # a key list that cannot be read never holds a turn
        logger.warning("the keys on %s could not be read, the turn goes on", engine, exc_info=True)
        return None

"""A hosted install's seats and running agents follow its licence.

When the cloud licence in force has fewer seats than people, the people
over the plan are locked (``users.seat_locked_at``); when it allows fewer
agents, the agents over it are paused (``agents.paused_at``). Nothing is
deleted or moved, and the plan growing gives them back.

ONE rule decides who (``decide``):
- People are ranked: every owner row first, then admins, then creators and
  members together, each group by its last activity (the later of the last
  sign-in and the newest use of a sign-in), newest first, then by when the
  account was made, then by its id. A person who never signed in ranks last
  in their group. Every owner row keeps its seat; with no owner row the rule's
  first person keeps it.
- Agents are ranked by when they were made, oldest first, then by slug: the
  first agent an install made is the last one paused.
- Nobody swaps: a person who holds a seat keeps it while the plan has room,
  and an agent that runs keeps running. Over the cap the lowest-ranked lose
  it; under the cap the highest-ranked locked ones get it back.

The pass (``reconcile``) acts only on a cloud licence it can read that names
this install: with none (nothing pushed yet, a key that cannot be read, an
outage) it changes nothing, so absence never locks anyone. A licence's expiry
is not read here. It runs after a push (stored, or the licence in force sent
again), at the boot, and after an admin removes a person or an agent, always
under ``LOCK``. With the flag off it runs at the boot alone and clears every
lock and pause an install moved from the cloud carried.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import config
from auth import license as L, roles
from storage.identity import db_seats
from storage.pg import run_db

logger = logging.getLogger("otodock")

# Every push and every pass: the second reads what the first wrote.
LOCK = asyncio.Lock()

_OWNER, _ADMIN, _OTHER = 0, 1, 2
# A pass that found no licence logs it once per process.
_no_licence_logged = False


def _when(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    return L._parse_iso(value)


def _last_active(person: dict) -> datetime | None:
    seen = [t for t in (_when(person.get("last_login")), _when(person.get("last_used"))) if t]
    return max(seen) if seen else None


def rank_people(people: list[dict]) -> list[dict]:
    """The people in the order the seats go to them."""
    def key(person: dict):
        group = _OWNER if person.get("is_owner") else _ADMIN if roles.is_admin(person.get("role")) else _OTHER
        active = _last_active(person)
        made = _when(person.get("created_at"))
        return (group, active is None, -(active.timestamp() if active else 0.0),
                made.timestamp() if made else float("inf"), person.get("sub") or "")
    return sorted(people, key=key)


def rank_agents(agents: list[dict]) -> list[dict]:
    """The agents in the order they keep running."""
    def key(agent: dict):
        made = _when(agent.get("created_at"))
        return (made.timestamp() if made else float("inf"), agent.get("slug") or "")
    return sorted(agents, key=key)


def _people_changes(people: list[dict], seats: int) -> tuple[list[str], list[str]]:
    ranked = rank_people(people)
    kept = {p["sub"] for p in ranked if p.get("is_owner")} or ({ranked[0]["sub"]} if ranked else set())
    unlock = [p["sub"] for p in ranked if p["sub"] in kept and p.get("seat_locked_at")]
    holding = [p for p in ranked if p["sub"] in kept or not p.get("seat_locked_at")]
    locked = [p for p in ranked if p["sub"] not in kept and p.get("seat_locked_at")]
    lock: list[str] = []
    if len(holding) > seats:
        over = len(holding) - seats
        for person in reversed(holding):
            if over == 0:
                break
            if person["sub"] not in kept:
                lock.append(person["sub"])
                over -= 1
    elif len(holding) < seats:
        unlock += [p["sub"] for p in locked[:seats - len(holding)]]
    return lock, unlock


def _agent_changes(agents: list[dict], limit: int) -> tuple[list[str], list[str]]:
    ranked = rank_agents(agents)
    running = [a for a in ranked if not a.get("paused_at")]
    paused = [a for a in ranked if a.get("paused_at")]
    if limit == L.UNLIMITED:
        return [], [a["slug"] for a in paused]
    if len(running) > limit:
        return [a["slug"] for a in running[limit:]], []
    return [], [a["slug"] for a in paused[:limit - len(running)]]


def decide(people: list[dict], agents: list[dict], seats: int, agent_limit: int) -> db_seats.SeatChanges:
    """The one seat rule: who is locked and unlocked, which agents are paused
    and woken, for these rows under these caps."""
    lock, unlock = _people_changes(people, seats)
    pause, wake = _agent_changes(agents, agent_limit)
    return db_seats.SeatChanges(lock=lock, unlock=unlock, pause=pause, wake=wake)


def licence_in_force() -> L.LicenseInfo | None:
    """The cloud licence on file when it can be read and names this install."""
    from services.billing import relay_client
    lic = L.read_cloud_licence(L.get_license_key())
    if lic is None or lic.install_id != relay_client.get_install_id():
        return None
    return lic


def _apply_hosted() -> db_seats.SeatChanges | None:
    global _no_licence_logged
    lic = licence_in_force()
    if lic is None:
        if not _no_licence_logged:
            logger.info("Seats: no cloud licence in force can be read, so nobody is locked or paused")
            _no_licence_logged = True
        return None
    _no_licence_logged = False
    changes = db_seats.apply(lambda people, agents: decide(people, agents, lic.max_users, lic.agent_limit))
    for sub in changes.lock:
        logger.warning("Seats: a person has no seat on the plan (%d seats): %s", lic.max_users, sub)
    for slug in changes.pause:
        logger.warning("Seats: agent %s is paused on the plan (%d agents)", slug, lic.agent_limit)
    if changes.unlock or changes.wake:
        logger.info("Seats: %d people and %d agents are back on the plan",
                    len(changes.unlock), len(changes.wake))
    return changes


async def reconcile() -> db_seats.SeatChanges | None:
    """One pass, by the caller holding ``LOCK``: the rows written, then what is
    live of each newly locked person and paused agent ended. None when no
    licence could be read (nothing changed)."""
    changes = await run_db(_apply_hosted)
    if changes:
        await _end_what_is_live(changes)
    return changes


async def run(reason: str) -> db_seats.SeatChanges | None:
    """A pass under ``LOCK`` (a removal, the boot); a self-hosted install's
    boot clears every lock and pause instead. A hosted install's boot first
    reads the paused agents into memory, so they are paused whatever the pass
    can read."""
    async with LOCK:
        if not config.OTODOCK_CLOUD:
            if reason != "boot":
                return None
            people, agents = await run_db(db_seats.clear_all)
            if people or agents:
                logger.info("Seats: a self-hosted install locks nobody: %d people and %d agents are back",
                            people, agents)
            return None
        if reason == "boot":
            await run_db(db_seats.load_paused)
        return await reconcile()


async def after_removal() -> None:
    """The pass after an admin removed a person or an agent, after the
    removal's last write: the next in the rule's order takes the place it
    freed. A failure is logged; the next push or start runs the pass again.
    A self-hosted install runs none."""
    if not config.OTODOCK_CLOUD:
        return
    try:
        await run("removal")
    except Exception:
        logger.exception("The seat pass after a removal failed (the next push or start runs it again)")


def state() -> dict:
    """What a push's answer and the licence read carry of the pass (on the DB
    executor)."""
    people, agents = db_seats.held_back()
    return {"people_without_seat": people, "agents_paused": agents}


async def _end_what_is_live(changes: db_seats.SeatChanges) -> None:
    """A newly locked person's sockets, chats and runs; a newly paused
    agent's sessions, runs, meetings, calls and app servers. Nothing is
    deleted. A start that passed its check before the write is caught by a
    second sweep a few seconds later."""
    from api.auth import seat_lock_live
    await seat_lock_live.end(changes)

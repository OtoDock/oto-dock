"""Who is told: the cached list of an agent's members and admins (refreshed behind
the read, dropped on offboarding, warmed at start), the users who see a chat's live
state, and the users a notification's scope resolves to."""

import asyncio
import logging
import time
from dataclasses import dataclass

import psycopg

from auth import roles
from storage.automation import notification_store

logger = logging.getLogger("otodock.notifications")


# --- Audience cache: who sees a shared-only or task chat's live state ---
#
# The agent's members plus every platform admin are read on every turn edge
# of every shared-only chat and agent-scope task run, from synchronous
# callers on the loop AND from the tailers' worker threads. The list is
# served from memory: an entry lives _AUDIENCE_TTL_S and is then refreshed
# behind the read (an executor job on the loop, a synchronous read on a
# worker thread). A person whose access an admin takes away is dropped at
# once through the offboarding event and every attach path and platform role
# change invalidates the entries it touches, so the TTL bounds only the
# changes that raise neither (an identity provider's role change at login, a
# row written outside the routes).
# Every read takes the entry's generation before it reads the store, so a
# read that started before a drop or an invalidation is discarded when it
# lands. An agent with no entry yet is a placeholder until its first read
# lands: a fan-out on the loop is answered with nobody meanwhile, every other
# read reads the store.

_AUDIENCE_TTL_S = 30.0


@dataclass
class _AudienceEntry:
    members: tuple[tuple[str, str], ...]   # (sub, role): admins as ``admin``
    fetched_at: float
    getter: object          # the store function that filled it (a stand-in misses)
    generation: int = 0     # bumped by every drop and invalidation
    stale: bool = False
    refreshing: bool = False
    placeholder: bool = False   # no list read yet: it answers fan-outs only


_audience: dict[str, _AudienceEntry] = {}


def agent_audience(agent: str, *, fan_out: bool = False, floor: str | None = None) -> list[str]:
    """Every user of ``agent`` (its members and the platform admins), from
    the cache, as a fresh list; ``floor`` keeps those at or above that
    per-agent role (``roles.meets_floor``). Callable from any thread. A miss
    (an agent with no entry yet) reads the store on the caller's thread,
    except a ``fan_out`` read on the loop: a caller that only delivers
    frames is answered with nobody at once while one executor job fills the
    entry, and the next frame reaches the audience. A check that refuses on
    the answer never passes ``fan_out``."""
    if not agent:
        return []
    members = _audience_of(agent, fan_out=fan_out)
    return [sub for sub, role in members if floor is None or roles.meets_floor(role, floor)]


def _audience_of(agent: str, *, fan_out: bool) -> tuple[tuple[str, str], ...]:
    """The members of ``agent`` from the cache, refreshed as
    ``agent_audience`` says."""
    getter = notification_store.get_agent_members
    entry = _audience.get(agent)
    if entry is None or entry.getter is not getter:
        entry = _audience[agent] = _placeholder(getter)
        return _refresh_audience(agent, entry, getter, fan_out=fan_out)
    if not entry.stale and time.monotonic() - entry.fetched_at < _AUDIENCE_TTL_S:
        return entry.members
    return _refresh_audience(agent, entry, getter, fan_out=fan_out)


def _placeholder(getter) -> _AudienceEntry:
    return _AudienceEntry((), 0.0, getter, stale=True, placeholder=True)


def _refresh_audience(agent: str, entry: _AudienceEntry, getter, *,
                      fan_out: bool) -> tuple[tuple[str, str], ...]:
    """A stale or placeholder entry. On the loop thread a stale entry is
    served and refreshed in one executor job (one in flight per agent), and
    a placeholder is served so to a fan-out only. On any other thread, and
    for a placeholder an exact caller reads, the store is read right there.
    The generation is taken before the read: an invalidation that lands
    during it keeps the entry stale."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None or (entry.placeholder and not fan_out):
        generation = entry.generation
        try:
            members = tuple(getter(agent))
        except Exception:
            if entry.placeholder and _audience.get(agent) is entry:
                _audience.pop(agent, None)
            raise
        _store_audience(agent, generation, members, getter)
        return members
    _start_audience_refresh(agent, entry, getter)
    return entry.members


def _start_audience_refresh(agent: str, entry: _AudienceEntry, getter) -> None:
    if not entry.refreshing:
        entry.refreshing = True
        from core import background
        background.spawn(_refresh_audience_job(agent, entry.generation, getter), name="refresh",
                         owner="audience", at_stop=background.FINISH)


async def _refresh_audience_job(agent: str, generation: int, getter) -> None:
    from storage.pg import run_db
    try:
        members = tuple(await run_db(getter, agent))
    except psycopg.Error:
        logger.warning("audience refresh of %s failed; serving the last list",
                       agent, exc_info=True)
        entry = _audience.get(agent)
        if entry is not None:
            entry.refreshing = False
        return
    _store_audience(agent, generation, members, getter)


def _store_audience(agent: str, generation: int, members: tuple[tuple[str, str], ...],
                    getter) -> None:
    """Land a refreshed list unless the entry moved on while the read was in
    flight (a drop, an invalidation): then it stays stale and the next read
    refreshes again."""
    entry = _audience.get(agent)
    if entry is None or entry.getter is not getter:
        return
    entry.refreshing = False
    if entry.generation != generation:
        return
    _audience[agent] = _AudienceEntry(members, time.monotonic(), getter, generation)


def invalidate_audience(agent: str = "") -> None:
    """Mark one agent's entry, or every entry, for a refresh on its next
    read. An agent with no entry yet gets one filled when this runs on the
    loop (its creation, a community install), so its first turn edge finds
    its audience."""
    entries = [_audience.get(agent)] if agent else list(_audience.values())
    for entry in entries:
        if entry is not None:
            entry.stale = True
            entry.generation += 1
    if agent and entries[0] is None:
        _fill_new_audience(agent)


def _fill_new_audience(agent: str) -> None:
    """One executor job fills a missing entry; off the loop the first read
    fills it instead."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    getter = notification_store.get_agent_members
    entry = _audience.setdefault(agent, _placeholder(getter))
    if entry.placeholder:
        _start_audience_refresh(agent, entry, getter)


def _drop_from_audience(sub: str, agents) -> None:
    for agent in agents:
        entry = _audience.get(agent)
        if entry is None:
            continue
        _audience[agent] = _AudienceEntry(
            tuple(m for m in entry.members if m[0] != sub), entry.fetched_at,
            entry.getter, entry.generation + 1, stale=True,
            placeholder=entry.placeholder)


async def _on_offboard(event) -> None:
    """The offboarding subscriber: a person who lost access to an agent
    leaves its audience before the admin's request completes; a lost row
    with access kept (a platform admin unassigned) and a lower role (the
    entry carries roles) leave it at once and come back at the new role when
    its refresh lands (a demoted editor never gets the next frame of the
    agent's own runs); a deleted person leaves every entry."""
    from services.agents import offboarding
    if event.reason == offboarding.DELETED:
        _drop_from_audience(event.sub, list(_audience))
    elif event.reason == offboarding.DEMOTED:
        # Out at once, back at the new role when the refresh lands: a stale
        # entry is served on the loop while it refreshes.
        _drop_from_audience(event.sub, [a.agent for a in event.agents])
    elif event.reason == offboarding.REMOVED:
        _drop_from_audience(event.sub, [a.agent for a in event.agents if a.lost_access])
        for loss in event.agents:
            if not loss.lost_access:
                invalidate_audience(loss.agent)


def _register_audience_invalidation() -> None:
    from services.agents import offboarding
    offboarding.subscribe("audience-cache", _on_offboard, priority=5)


def _read_all_audiences() -> dict[str, tuple[tuple[str, str], ...]]:
    from storage.agents import agent_store
    return {a["slug"]: tuple(notification_store.get_agent_members(a["slug"]))
            for a in agent_store.get_all_agents()}


async def warm_up() -> None:
    """The boot's job ``audience-warmup``: the cache filled for every agent
    in one executor job, so the first turn edge of an agent finds its
    entry."""
    from storage.pg import run_db
    getter = notification_store.get_agent_members
    try:
        lists = await run_db(_read_all_audiences)
    except psycopg.Error:
        logger.warning("audience warm-up failed; entries fill on first use", exc_info=True)
        return
    now = time.monotonic()
    for agent, members in lists.items():
        if agent not in _audience:
            _audience[agent] = _AudienceEntry(members, now, getter)


def reset_audience_cache() -> None:
    """Forget every entry (tests; a refresh left on a loop that ended is in
    that loop's registry, never read again)."""
    _audience.clear()


def chat_status_targets(owner_sub: str, agent: str) -> list[str]:
    """Real users who should see live/read state for a chat owned by
    ``owner_sub``: the owner — or, for a synthetic owner, the agent's editor
    tier (admins included). Synthetic owners are the shared-only chat owner
    (``agent::<slug>``) AND the scheduler's agent-scope task-chat owner
    (``task::<slug>``). A chat of either runs as the agent, which takes the
    editor tier: a run, a delegated worker, a Shared-only pool's chat. The
    synthetic paths read the audience cache as a fan-out (every caller
    delivers frames, never a store read on the loop)."""
    from core.session.visibility import is_shared_chat_owner, is_task_chat_owner
    if is_shared_chat_owner(owner_sub) or is_task_chat_owner(owner_sub):
        if not agent:
            return []
        try:
            members = _audience_of(agent, fan_out=True)
        except psycopg.Error:
            return []
        return [sub for sub, role in members if roles.can_edit(role)]
    return [owner_sub] if owner_sub else []


# --- Target resolution ---

def resolve_targets(scope: str, target: str | None, audience: str | None = None) -> list[str]:
    """Resolve notification scope + target to a list of user_sub IDs. An
    agent-scope ``audience`` (who is told: the lowest per-agent role) keeps
    the agent's users at or above it, platform admins always; it narrows
    the agent's users, never widens them."""
    if scope == "user":
        return [target] if target else []
    elif scope == "agent":
        if not target:
            return []
        if audience:
            return [sub for sub, role in notification_store.get_agent_members(target)
                    if roles.meets_floor(role, audience)]
        return notification_store.get_agent_user_subs(target)
    elif scope == "global":
        return notification_store.get_all_user_subs()
    elif scope == "admin":
        return notification_store.get_admin_user_subs()
    return []

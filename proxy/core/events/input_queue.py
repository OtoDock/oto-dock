"""The chat's input queue: the messages typed while its turn runs.

The queue belongs to the CHAT, not to the socket that typed into it: one
registry per chat, write-through to ``chat_input_queue`` (one row per
message while it waits, so a proxy restart loses nothing), loaded from the
table on the chat's first touch. A message leaves the queue when a turn
accepts it (``accept_job``: the row goes and the ``chat_messages`` row lands
in one lane job, ordered after every block the turn produced before it),
when its author cancels it, when the person's sign-in ends, or when the turn
it waited for ends other than cleanly or is stopped, in which case it is
RETURNED to its author's composer (``return_items``) rather than sent into
the same wall. Every queue frame reaches every socket of the chat's audience
and of the items' authors (``fan_out``), so a second tab or a teammate on a
shared chat sees the same chips.

At every pump end the registry delivers what still waits (``on_pump_end``):
an attached viewer drains its own messages on its loop's way out, and what
is left after a short grace, or at once with no viewer, goes out headless as
its author, through a connection object of that person (``deliver``): the
same code a socket runs for a turn, with the sender's gates. Every turn
starter that takes queued input holds the chat's claim (``try_claim``) until
its pump is registered, so two of them never start two turns.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from core import background
from core.events import chat_writer
from core.events.common_events import TurnInput
from storage import database as task_store
from storage.pg import run_db
from ws import wire_events as wire

if TYPE_CHECKING:
    from ws.dashboard import DashboardConnection

logger = logging.getLogger("otodock")

#: Waiting messages a chat holds at most (a client cannot grow the table
#: without bound by spamming ``chat`` while a turn streams).
CAP = 64
#: Accepted ids a chat remembers, so a re-send after a reconnect of a
#: message the turn already took is acked, not queued twice.
ACCEPTED_MEMORY = 64
#: How long after a pump's end an attached viewer gets to drain its own
#: messages before the headless delivery takes what is left.
VIEWER_GRACE_S = 2.0

QUEUED = "queued"
DUPLICATE = "duplicate"
ACCEPTED = "accepted"
FULL = "full"

#: The author a turn that acts for nobody takes the messages of
#: (``take``): no message carries it, so it takes none.
NOBODY = "\0"

#: What a delivery's driver answers (``_deliver_queued``): the turn went
#: out, the author may not run it (the messages go back with the card), or
#: the turn could not start (the messages wait for the next end or touch).
DELIVERY_SENT = "sent"
DELIVERY_GATED = "gated"
DELIVERY_DEFERRED = "deferred"


class ChatCause(str):
    """A refusal's sentence that everyone who may open the chat may read:
    the only kind a returned message's card carries (``return_items``). The
    sender's gates mark it (``_sender_refusal``). Any other sentence, one
    about the sender's own account in a chat others open among them, stays a
    plain ``str`` and the card names no cause."""

#: A message waits for its chat's machine to reconnect (the ``queued`` chip's
#: ``waiting``, FROZEN wire): held in memory on the item, cleared when the
#: machine is back.
WAITING_RECONNECT = "reconnect"
#: A message waits for its chat's machine, connected but silent, to answer
#: the resume probe (the ``queued`` chip's ``waiting``, FROZEN wire): cleared,
#: and the queue armed, when the probe answers or its watcher's wait ends
#: (``ws/resume_wait``).
WAITING_MACHINE = "machine"
#: A message waits for a teammate's live terminal on its chat to close (its
#: author may not drive that terminal): cleared, and the queue armed, when the
#: terminal closes.
WAITING_TERMINAL = "terminal"
#: A message waits for the platform, which holds new work for an update
#: (``core.drain``): it goes out when the platform is back, or at the
#: drain's resume.
WAITING_UPDATING = "updating"

#: Chats the registry holds before it evicts idle ones, and how long an entry
#: stays untouched before it counts as idle (its ``accepted`` memory answers a
#: re-send after a reconnect, which comes within seconds).
REGISTRY_CAP = 4096
IDLE_EVICT_S = 600.0

#: Chats being deleted or just deleted (``mark_deleting``), each with the
#: time its mark lapses: never while the route runs, a short while after
#: the row delete landed (a slow viewer's loop still asks after its
#: ``done``; the id is never reused). No starter claims them, no delivery
#: runs on them.
_deleting: dict[str, float] = {}
DELETED_LINGER_S = 60.0

#: The return of the messages typed for a computer that came back after its
#: day (``run_readopt._machine_resume_pass``): none goes out by itself.
PAST_DAY = "past_day"
#: The return of the messages a turn that failed was to take: the one return
#: a spoken message's conversation answers with an error.
TURN_FAILED = "turn_failed"
#: The queue row's own key for ``TurnInput.photos_dropped`` (its
#: ``event_data``, never the person's row).
PHOTOS_DROPPED = "photos_dropped"
#: The return reasons the server decides: the author also gets the card,
#: since the live frame that restores the composer can be lost.
_CARD_REASONS = {
    TURN_FAILED: wire.UNDELIVERED_TURN_FAILED,
    "drive_refused": wire.UNDELIVERED_QUEUED,
    PAST_DAY: wire.UNDELIVERED_QUEUED,
}


@dataclass(eq=False)
class QueuedInput:
    """One waiting message: who typed it, what the engine and the row each
    get (``TurnInput``), the connection it came from (its id, and in this
    process its object, which a headless delivery may drive as that
    person), its place in the queue's sequence, and the chat its author was
    viewing when that is not the queue's own (a task chat viewed through a
    sibling run's pump)."""

    queue_id: str
    chat_id: str
    author_sub: str
    item: TurnInput
    origin_conn: str = ""
    seq: int = 0
    view_chat_id: str = ""
    conn: Any = field(default=None, repr=False)
    waiting: str = ""
    # The words' one ending (``end_items``), in this process only: ``(outcome,
    # the pump that took them or None, a return's reason or "")``, called
    # once, on the loop, at every way the item leaves the queue. A spoken message's conversation follows
    # its words with it. Never in the table: after a restart the item comes
    # back without it and goes out as a typed message.
    on_end: Any = field(default=None, repr=False)
    ended: bool = field(default=False, repr=False)

    def chip(self) -> dict:
        """The keys a ``queued`` frame and a ``queue_snapshot`` entry carry."""
        out = {"queue_id": self.queue_id, "text": self.item.text,
               "author_sub": self.author_sub, **self.item.frame_fields()}
        if self.view_chat_id:
            out["view_chat_id"] = self.view_chat_id
        if self.waiting:
            out["waiting"] = self.waiting
        return out


def row_to_input(row: dict) -> QueuedInput:
    """A ``chat_input_queue`` row as the waiting message it holds."""
    meta = json.loads(row.get("event_data") or "{}") if row.get("event_data") else {}
    images = json.loads(row.get("images") or "[]") if row.get("images") else []
    return QueuedInput(
        queue_id=row["queue_id"], chat_id=row["chat_id"],
        author_sub=row.get("author_sub") or "",
        item=TurnInput(text=row.get("text") or "", cli_text=row.get("cli_text") or "",
                       images=images, image_meta=list(meta.get("images") or []),
                       files=list(meta.get("files") or []),
                       card=meta.get("card") if isinstance(meta.get("card"), dict) else None,
                       photos_dropped=int(meta.get(PHOTOS_DROPPED) or 0)),
        origin_conn=row.get("origin_conn") or "",
    )


#: How a waiting message left the queue (``QueuedInput.on_end``).
TAKEN, RETURNED, CANCELLED, DROPPED = "taken", "returned", "cancelled", "dropped"


def end_items(items: list[QueuedInput], outcome: str, pump=None, *, reason: str = "") -> None:
    """Each item's one ending: its ``on_end`` called once with ``outcome``,
    the pump that took it (TAKEN) and a return's reason (``return_items``),
    never twice for one item."""
    for qi in items:
        if qi.ended:
            continue
        qi.ended = True
        if qi.on_end is None:
            continue
        try:
            qi.on_end(outcome, pump, reason)
        except Exception:  # one item's ending must not stop the others'
            logger.exception("chat=%s: a waiting message's ending failed", qi.chat_id[:8])


def accepted_rows(taken: list[QueuedInput], extra_meta: dict | None = None) -> list[dict]:
    """The rows ``task_store.accept_chat_inputs`` writes for ``taken``: one
    user message per entry, its attachment meta with ``extra_meta``, and
    the photo notice right after an entry whose photos did not all reach
    the agent."""
    rows = []
    for qi in taken:
        meta = dict(qi.item.event_meta)
        if extra_meta:
            meta.update(extra_meta)
        row: dict[str, Any] = {"queue_id": qi.queue_id, "text": qi.item.text,
                               "event_data": json.dumps(meta) if meta else "", "author_sub": qi.author_sub}
        if qi.item.photos_dropped:
            row["notice"] = (wire.SYSTEM, json.dumps(wire.photos_not_attached_block(qi.item.photos_dropped)))
        rows.append(row)
    return rows


def tell_photos(chat_id: str, taken: list[QueuedInput], *, joined: bool = False) -> None:
    """The notice ``accepted_rows`` wrote after each of ``taken`` that lost a
    photo, to the chat's audience and its author: sent after the frame of the
    message itself, as the idle send tells its sender. ``joined``: the
    messages went out as one row (typed into a terminal), with one notice."""
    lost = [qi for qi in taken if qi.item.photos_dropped]
    if joined and lost:
        fan_out(chat_id, wire.photos_not_attached_block(sum(qi.item.photos_dropped for qi in lost)),
                authors={qi.author_sub for qi in lost})
        return
    for qi in lost:
        fan_out(chat_id, wire.photos_not_attached_block(qi.item.photos_dropped),
                authors=(qi.author_sub,))


def combined_fields(items: list[QueuedInput]) -> dict:
    """The text and the attachments of several messages as one composer
    restore or one drained bubble: texts joined with a blank line, the
    attachment meta concatenated."""
    batch = TurnInput.combine([qi.item for qi in items])
    return {"text": batch.text, **batch.frame_fields()}


@dataclass
class ChatInputQueue:
    chat_id: str
    items: list[QueuedInput] = field(default_factory=list)
    accepted: deque = field(default_factory=lambda: deque(maxlen=ACCEPTED_MEMORY))
    owner_sub: str = ""
    agent: str = ""
    # A turn starter that takes queued input holds it from its check of the
    # chat until its pump is registered (``try_claim`` / ``release``): the
    # holder's token, so only that holder's release frees it. Whose turn it
    # brings up rides beside it (``(person, by)``, ``turn_holder.live``):
    # None when the holder names nobody it starts a turn for.
    _claim: object | None = None
    _claim_for: tuple[str, str] | None = None
    _seq: int = 0
    _loaded: bool = False
    _loading: asyncio.Future | None = None
    # Queue ids ``drop_where`` removed: a batch a delivery took before the
    # drop and puts back after a deferral leaves them out.
    _dropped: set = field(default_factory=set)
    touched: float = field(default_factory=time.monotonic)

    async def load(self) -> bool:
        """The rows and the chat's owner and agent, once per process (a
        concurrent first touch awaits the same read). True when this call
        restored waiting rows from the table."""
        if self._loaded:
            return False
        if self._loading is not None:
            await asyncio.shield(self._loading)
            return False
        loop = asyncio.get_running_loop()
        self._loading = loop.create_future()
        restored: list[QueuedInput] = []
        try:
            cid = self.chat_id
            rows, chat = await run_db(lambda: (task_store.list_chat_input_queue(cid),
                                               task_store.get_chat(cid)))
            known = {qi.queue_id for qi in self.items}
            restored = [row_to_input(r) for r in rows if r["queue_id"] not in known]
            for qi in restored:
                qi.seq = self._next_seq()
            # The rows waited before anything added in this process.
            self.items[:0] = restored
            if chat:
                self.owner_sub = chat.get("user_sub") or ""
                self.agent = chat.get("agent") or ""
            self._loaded = True
            if restored:
                logger.info("chat=%s: %s queued message(s) loaded "
                            "from the table", cid[:8], len(restored))
        finally:
            fut, self._loading = self._loading, None
            if not fut.done():
                fut.set_result(None)
        return bool(restored)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def seq(self) -> int:
        """The sequence number of the newest item ever queued here: a return
        bounded by it leaves every later item for the next turn."""
        return self._seq

    def find(self, queue_id: str) -> QueuedInput | None:
        return next((qi for qi in self.items if qi.queue_id == queue_id), None)

    def index_of(self, queue_id: str) -> int:
        return next((i for i, qi in enumerate(self.items) if qi.queue_id == queue_id), -1)

    def of(self, author_sub: str) -> list[QueuedInput]:
        return [qi for qi in self.items if qi.author_sub == author_sub]

    def snapshot(self) -> list[dict]:
        return [qi.chip() for qi in self.items]

    def audience(self) -> list[str]:
        """The subs whose sockets see this chat's queue: the owner, or every
        user of the agent for a chat that runs as it."""
        from services.notifications.notification_manager import chat_status_targets
        return chat_status_targets(self.owner_sub, self.agent)

    @property
    def claimed(self) -> bool:
        return self._claim is not None

    def holds(self, token: object | None) -> bool:
        """``token`` is the claim the chat is held by."""
        return token is not None and self._claim is token

    def try_claim(self, person: str | None = None, by: str = "") -> object | None:
        """The chat for one turn starter: its token when no pump drives the
        chat, no other starter holds it and it is not being deleted, else
        None. A check and a set with no await between. A chat getting ready
        is not refused here: its own first turn takes the claim (the kick,
        headless when the person left during the spawn); the delivery and
        the viewer's drain ask the hold themselves. ``person``: whom the turn
        it brings up acts for ("" nobody, ``by`` then the person who set it
        up), None for a hold that starts no turn of its own."""
        from core.events.stream_pump import _active_pumps
        if deleting(self.chat_id):
            return None
        live = _active_pumps.get(self.chat_id)
        # A failed pump keeps the chat until it leaves the registry: its end
        # returns the messages queued before the failure first, so a starter
        # meanwhile cannot take them as a delivery.
        if self._claim is not None or (live is not None and (
                not live.is_done or getattr(live, "_return_upto", None) is not None)):
            return None
        self._claim = object()
        self._claim_for = None if person is None else (person, by)
        return self._claim

    def claimed_for(self) -> tuple[str, str] | None:
        """``(person, by)`` of the turn the claim's holder brings up, None
        when nobody holds the chat or the holder starts no turn."""
        return self._claim_for if self._claim is not None else None

    def release(self, token: object | None, *, rearm: bool = True) -> None:
        """Free the chat if ``token`` still holds it (a second release, or a
        stale holder's, changes nothing). Messages still waiting with no
        pump to drain them go out as the next turn (the holder's start
        failed, or it held the chat for someone else's messages), unless
        ``rearm`` is off: a delivery whose turn could not start would arm
        itself again at once."""
        if token is None or self._claim is not token:
            return
        self._claim = None
        self._claim_for = None
        if not rearm:
            return
        from core.events.stream_pump import _active_pumps
        live = _active_pumps.get(self.chat_id)
        if self.items and (live is None or live.is_done):
            arm(self.chat_id)

    async def add(self, queue_id: str, author_sub: str, item: TurnInput, *,
                  origin_conn: str = "", conn: Any = None, view_chat_id: str = "",
                  waiting: str = "", on_end: Any = None,
                  ) -> tuple[str, QueuedInput | None, int]:
        """Queue one message: ``(QUEUED, the entry, its index)``, or
        ``DUPLICATE`` with the entry still waiting under that id for the same
        author, ``ACCEPTED`` for an id a turn already took, ``FULL`` at the
        cap. An id another person already holds is re-minted. ``on_end``:
        the entry's one ending. A spoken message's table row holds its raw
        words: what the engine reads of it lives only while its conversation
        does, so a restart sends it as a typed message."""
        await self.load()
        found = self.find(queue_id)
        if found is not None:
            if found.author_sub == author_sub:
                return DUPLICATE, found, self.index_of(queue_id)
            queue_id = mint_queue_id()
        elif queue_id in self.accepted:
            return ACCEPTED, None, -1
        if len(self.items) >= CAP:
            return FULL, None, -1
        if not waiting:
            from core import drain
            if drain.holding():
                waiting = WAITING_UPDATING
        qi = QueuedInput(queue_id=queue_id, chat_id=self.chat_id, author_sub=author_sub,
                         item=item, origin_conn=origin_conn, seq=self._next_seq(),
                         view_chat_id=view_chat_id, conn=conn, waiting=waiting, on_end=on_end)
        self.items.append(qi)
        meta = item.event_meta
        if item.photos_dropped:
            meta[PHOTOS_DROPPED] = item.photos_dropped
        await chat_writer.submit(
            self.chat_id,
            functools.partial(
                task_store.enqueue_chat_input, self.chat_id, queue_id, author_sub,
                text=item.text, cli_text=item.text if item.spoken else item.cli_text,
                event_data=json.dumps(meta) if meta else "",
                images=json.dumps(item.images) if item.images else "",
                origin_conn=origin_conn,
            ),
            label="queue_add",
        )
        return QUEUED, qi, self.index_of(queue_id)

    async def remove(self, qi: QueuedInput) -> int:
        """Take one waiting message out (a cancel): the index it had, -1
        when it is no longer waiting."""
        index = self.index_of(qi.queue_id)
        if index < 0 or self.items[index] is not qi:
            return -1
        self.items.pop(index)
        end_items([qi], CANCELLED)
        await self.drop_job([qi])
        return index

    def take(self, author_sub: str | None = None, *, upto_seq: int | None = None,
             ) -> list[QueuedInput]:
        """Take the waiting messages of ``author_sub`` (every message for
        None), up to ``upto_seq`` when given, out of the queue, in queue
        order, for a turn or a return: the rows stay until ``accept_job``
        turns them into user rows or ``drop_job`` deletes them, and
        ``put_back`` returns entries a taker could not use."""
        taken = [qi for qi in self.items
                 if (author_sub is None or qi.author_sub == author_sub)
                 and (upto_seq is None or qi.seq <= upto_seq)]
        if taken:
            gone = {id(qi) for qi in taken}
            self.items[:] = [qi for qi in self.items if id(qi) not in gone]
        return taken

    def put_back(self, taken: list[QueuedInput]) -> None:
        """Entries a taker could not send go back ahead of the rest, once
        each (an entry dropped meanwhile stays gone)."""
        held = {qi.queue_id for qi in self.items}
        self.items[:0] = [qi for qi in taken
                          if qi.queue_id not in self._dropped and qi.queue_id not in held]
        self.items.sort(key=lambda qi: qi.seq)

    @property
    def idle(self) -> bool:
        """Nothing waits, nobody holds or loads it, and it was not touched
        for ``IDLE_EVICT_S``: the registry may forget it."""
        return (not self.items and self._claim is None and self._loading is None
                and time.monotonic() - self.touched > IDLE_EVICT_S)

    def accept_job(self, taken: list[QueuedInput], *, extra_meta: dict | None = None,
                   pump=None) -> asyncio.Future:
        """The turn took ``taken``: their queue rows go and one user message
        per entry lands, in one lane job submitted NOW (the caller orders it
        by submitting it before anything else of the turn). The future
        resolves to the message ids. An entry with no queue id (a voice
        utterance, a nudge) is a row only. Once the rows landed each entry
        ends as taken by ``pump``, before the caller's own continuation and
        so before the engine has the batch; a failed write ends nothing (the
        entries wait again)."""
        rows = accepted_rows(taken, extra_meta)
        self.accepted.extend(qi.queue_id for qi in taken if qi.queue_id)
        fut = chat_writer.submit(
            self.chat_id,
            functools.partial(task_store.accept_chat_inputs, self.chat_id, rows),
            label="queue_accept",
        )

        def _landed(f: asyncio.Future) -> None:
            if not f.cancelled() and f.exception() is None:
                end_items(taken, TAKEN, pump)
        fut.add_done_callback(_landed)
        return fut

    def drop_job(self, taken: list[QueuedInput]) -> asyncio.Future:
        """The rows of entries that leave without a turn (a cancel, a
        return, a refusal, a revocation, a terminal that took them as one
        typed message): each ends as dropped unless it ended already."""
        end_items(taken, DROPPED)
        ids = [qi.queue_id for qi in taken if qi.queue_id]
        cid = self.chat_id

        def _job() -> None:
            for qid in ids:
                task_store.delete_chat_input(cid, qid)
        return chat_writer.submit(cid, _job, label="queue_drop")


_registry: OrderedDict[str, ChatInputQueue] = OrderedDict()
#: The owner of the queue's background work (``core.background``).
OWNER = "input-queue"

#: A warmup's server-kicked first turn, enqueued and not yet started, per chat:
#: the monotonic time it was enqueued and the person it is for ("" nobody). A
#: kick starts within seconds of it; past ``FIRST_TURN_HOLD_S`` the hold no
#: longer counts (a kick that never ran).
_first_turns: dict[str, tuple[float, str]] = {}
FIRST_TURN_HOLD_S = 120.0


def hold_first_turn(chat_id: str, person: str) -> None:
    """The chat's first turn, for ``person``, is enqueued: a message sent
    now, and the queued delivery, wait behind it (its producer drains them
    after it)."""
    _first_turns[chat_id] = (time.monotonic(), person)


def first_turn_person(chat_id: str) -> str | None:
    """The person the chat's held first turn is for ("" nobody), None when no
    first turn is held (``getting_ready``'s hold, its age included)."""
    held = _first_turns.get(chat_id)
    if held is None or time.monotonic() - held[0] > FIRST_TURN_HOLD_S:
        return None
    return held[1]


def first_turn_started(chat_id: str) -> bool:
    """The first turn started, failed or was stopped: the hold ends (True
    when one was held)."""
    return _first_turns.pop(chat_id, None) is not None


def first_turn_not_run(chat_id: str) -> None:
    """The kick ended without a first turn running on the chat (its start
    failed or was refused, or it was dropped): what was sent while the chat
    got ready has no producer to drain it, so the queue's own delivery takes
    it (whether the hold was still set or had already lapsed)."""
    from core.events.stream_pump import _active_pumps
    first_turn_started(chat_id)
    live = _active_pumps.get(chat_id)
    if peek(chat_id) and (live is None or live.is_done):
        arm(chat_id)


def mark_deleting(chat_id: str) -> None:
    """The chat's delete began: nothing starts on it from here, and what
    waits in its queue goes with it (the rows cascade with the row; the
    entries here are dropped, nothing returned, no card)."""
    _deleting[chat_id] = math.inf
    q = _registry.get(chat_id)
    if q is not None:
        end_items(q.items, DROPPED)
        q.items.clear()


def unmark_deleting(chat_id: str, *, landed: bool) -> None:
    """The delete route ended. A landed delete keeps the mark a while; a
    failed one lifts it and forgets the chat's queue object, so the next
    touch reloads what the rows still hold, and delivers it."""
    if landed:
        now = time.monotonic()
        for cid, until in list(_deleting.items()):
            if until <= now:
                del _deleting[cid]   # nothing asks about a deleted chat again
        _deleting[chat_id] = now + DELETED_LINGER_S
        return
    _deleting.pop(chat_id, None)
    _registry.pop(chat_id, None)
    arm(chat_id)


def deleting(chat_id: str) -> bool:
    """Whether the chat's delete is in progress or landed lately."""
    until = _deleting.get(chat_id)
    if until is None:
        return False
    if until <= time.monotonic():
        _deleting.pop(chat_id, None)
        return False
    return True


def getting_ready(chat_id: str) -> bool:
    """The chat is warming, or its enqueued first turn has not started: what
    is sent now waits in the queue behind that first turn."""
    from core.session import warmup_registry
    if warmup_registry.get(chat_id) is not None:
        return True
    held = _first_turns.get(chat_id)
    if held is None:
        return False
    if time.monotonic() - held[0] > FIRST_TURN_HOLD_S:
        _first_turns.pop(chat_id, None)
        return False
    return True


def frozen() -> bool:
    """The proxy is shutting down or holds new work for a planned stop
    (``core.drain``): no return and no delivery, what waits stays in the
    table for the next process, or for the drain's resume."""
    from core import drain
    return drain.holding()


def _spawn(coro) -> None:
    background.spawn(coro, name=coro.__name__, owner=OWNER, at_stop=background.FINISH)


def get(chat_id: str) -> ChatInputQueue:
    """The chat's queue object (unloaded until ``loaded`` or a write)."""
    q = _registry.get(chat_id)
    if q is None:
        q = ChatInputQueue(chat_id=chat_id)
        _registry[chat_id] = q
        _evict_idle()
    else:
        _registry.move_to_end(chat_id)
    q.touched = time.monotonic()
    return q


def _evict_idle() -> None:
    """Past ``REGISTRY_CAP`` entries, forget the least recently touched
    idle ones; a queue with items, a claim or a load in flight stays (the
    table holds a forgotten queue's rows anyway, loaded again on its next
    touch)."""
    if len(_registry) <= REGISTRY_CAP:
        return
    for cid in list(_registry):
        if len(_registry) <= REGISTRY_CAP:
            break
        if _registry[cid].idle:
            del _registry[cid]


async def claim_when_free(chat_id: str, *, timeout: float, supersede: bool = False,
                          person: str | None = None, by: str = "") -> object | None:
    """The chat's claim for a starter that may wait for it: polled until no
    other starter holds it and (unless ``supersede``: the caller replaces its
    own pump, as a phone call's next turn does) no pump drives the chat, or
    ``timeout`` passes (None). ``person`` and ``by`` as ``try_claim``'s."""
    from core.events.stream_pump import _active_pumps
    if deleting(chat_id):
        return None
    q = get(chat_id)
    deadline = time.monotonic() + timeout
    while True:
        if supersede:
            if q._claim is None:
                q._claim = object()
                q._claim_for = None if person is None else (person, by)
                return q._claim
        else:
            claim = q.try_claim(person, by)
            if claim is not None:
                return claim
        if time.monotonic() >= deadline:
            live = _active_pumps.get(chat_id)
            logger.info("chat=%s: no claim after %.0fs "
                        "(%s"
                        "%s)",
                        chat_id[:8], timeout, 'a starter holds it' if q.claimed else 'a turn runs',
                        '' if live is None else ', pump ' + str(live.source_type))
            return None
        await asyncio.sleep(0.1)


async def loaded(chat_id: str) -> ChatInputQueue:
    """The chat's queue, loaded. Rows restored from the table on the first
    touch (messages queued before a restart) arm the delivery for their
    authors who have a live connection."""
    q = get(chat_id)
    if await q.load():
        arm(chat_id)
    return q


def peek(chat_id: str) -> list[QueuedInput]:
    """The waiting messages known in this process, without a read."""
    q = _registry.get(chat_id)
    return list(q.items) if q is not None else []


def busy(chat_id: str, *, own: object | None = None) -> bool:
    """The chat's queue still sends a turn: a starter holds the chat for one
    (not the asker's own hold, ``own``),
    or, while the queue may deliver at all (``deliver``'s own questions:
    nothing ``frozen``, the chat not ``deleting``), a waiting message has an
    author a delivery can run it as (``_driver_for``: a connection of
    theirs). A message no connection can deliver (restored after a restart
    while its author was away) waits for its author's next touch of the chat
    and sends nothing now. The lane gate waits on it
    (``lanes._await_lane_quiescence``)."""
    q = _registry.get(chat_id)
    if q is None:
        return False
    if q.claimed and not q.holds(own):
        return True
    if frozen() or deleting(chat_id):
        return False
    authors: dict[str, list[QueuedInput]] = {}
    for qi in q.items:
        authors.setdefault(qi.author_sub, []).append(qi)
    return any(_driver_for(author, items) is not None for author, items in authors.items())


def chats_queued_by(author_sub: str) -> list[str]:
    """The chats whose queue in this process holds a message of
    ``author_sub``."""
    return [q.chat_id for q in _registry.values() if q.of(author_sub)]


def is_claimed(chat_id: str) -> bool:
    """A turn starter holds the chat for the turn it is bringing up."""
    q = _registry.get(chat_id)
    return q is not None and q.claimed


def claimed_for(chat_id: str) -> tuple[str, str] | None:
    """``(person, by)`` of the turn a starter holding the chat brings up,
    None when none does (``ChatInputQueue.claimed_for``)."""
    q = _registry.get(chat_id)
    return q.claimed_for() if q is not None else None


def mint_queue_id() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# The frames
# ---------------------------------------------------------------------------

def fan_out(chat_id: str, frame: dict, *, authors=(), returned_to: dict[str, dict] | None = None,
            ) -> set[str]:
    """Push ``frame`` to every socket of the chat's audience and of
    ``authors`` through the live queue (drained during a turn and between
    turns alike). ``returned_to`` maps an author's sub to the composer fields
    their sockets get on top (``returned: true``, the text and the
    attachments). Returns the subs in ``returned_to`` that had no socket to
    take it."""
    from services.notifications.notification_manager import push_live
    q = get(chat_id)
    base = {**frame, "chat_id": chat_id}
    unreached: set[str] = set()
    targets = set(q.audience()) | {a for a in authors if a} | set(returned_to or {})
    for sub in targets:
        copy = dict(base)
        extra = (returned_to or {}).get(sub)
        if extra is not None:
            copy.update(extra)
            copy["returned"] = True
        if push_live(sub, copy, chat_agent=q.agent) == 0 and extra is not None:
            unreached.add(sub)
    return unreached


def steered_frame(chat_id: str, qi: QueuedInput, ids: list[int],
                  extra: dict | None = None) -> dict:
    """The ``steered`` frame of a message the running turn took: its row's
    id (its place in the chat), its queue id, its text and attachments."""
    return {"type": wire.STEERED, "chat_id": chat_id, "queue_id": qi.queue_id,
            "message_id": ids[0] if ids else None, "text": qi.item.text,
            **qi.item.frame_fields(), **(extra or {})}


async def record_steer_late(chat_id: str, qi: QueuedInput, pump, *,
                            extra_meta: dict | None = None,
                            frame_extra: dict | None = None) -> None:
    """A steer the engine accepted on a pump already done (its final save
    is queued on the lane, so the row lands after it): the row, then the
    frame to the chat's audience and the author, and the card of a message
    the engine may never have read when ``pump``'s ending says so. Waiting
    words the take ends are told of the chat's live pump, if any."""
    from core.events.stream_pump import _active_pumps
    q = await loaded(chat_id)
    live = _active_pumps.get(chat_id)
    ids = await q.accept_job([qi], extra_meta=extra_meta,
                             pump=live if live is not None and not live.is_done else None)
    fan_out(chat_id, steered_frame(chat_id, qi, ids, frame_extra), authors=(qi.author_sub,))
    tell_photos(chat_id, [qi])
    if pump.leaves_steers_unread():
        from core.events.turn_cards import shelve_undelivered
        shelve_undelivered(chat_id, [qi.item], reason=wire.UNDELIVERED_NOT_READ)


async def record_press_steer_late(chat_id: str, interaction: dict) -> None:
    """An app's note the engine took on a pump already done
    (``ChatStreamPump.record_press_steer``'s twin): the same ``app_action``
    row marked steered, on the lane after the pump's final save, then its
    frame to the chat's audience. Never a person's row."""
    from core.events import artifact_events
    await chat_writer.submit(chat_id, functools.partial(
        task_store.add_chat_message, chat_id, "event", "", event_type=wire.APP_ACTION,
        event_data=artifact_events.event_row_json(interaction, steered=True)), label="press_steer_late")
    fan_out(chat_id, artifact_events.ws_frame(interaction, chat_id, steered=True))


def fan_out_snapshot(chat_id: str) -> None:
    """The chat's whole queue to its audience (each client replaces its
    chips with it)."""
    q = get(chat_id)
    fan_out(chat_id, {"type": wire.QUEUE_SNAPSHOT, "messages": q.snapshot()},
            authors=tuple({qi.author_sub for qi in q.items}))


def clear_waiting(chat_id: str, reason: str = WAITING_RECONNECT) -> None:
    """What a chip waited for is over (the chat's machine is back, or a
    teammate's terminal closed: ``reason``): no chip keeps saying it. The mark
    lives in memory only, so a queue not loaded here has none."""
    marked = [qi for qi in peek(chat_id) if qi.waiting == reason]
    for qi in marked:
        qi.waiting = ""
    if marked:
        fan_out_snapshot(chat_id)


def clear_updating() -> None:
    """The platform takes new work again (a drain's resume): no chip of a
    loaded queue keeps saying it is updating."""
    for chat_id in list(_registry):
        clear_waiting(chat_id, WAITING_UPDATING)


def announce_queued(qi: QueuedInput, index: int) -> None:
    """The ``queued`` chip to the chat's audience and its author."""
    fan_out(qi.chat_id, {"type": wire.QUEUED, "index": index, **qi.chip()},
            authors=(qi.author_sub,))


async def _reopen_cards(taken: list[QueuedInput]) -> None:
    """A card's answer that leaves the queue unsent gives its click back
    (services/cards): the card is pressable again rather than reading
    "You answered" for a message the agent never got."""
    marked = [qi.item.card for qi in taken if qi.item.card]
    if not marked:
        return
    from storage.cards import db_cards
    for card in marked:
        try:
            await run_db(db_cards.unclaim_button, str(card.get("card_id") or ""), str(card.get("button") or ""))
        except Exception:
            logger.exception("a card's click could not be given back (card %s)", card.get("card_id"))


async def return_items(chat_id: str, taken: list[QueuedInput], reason: str, *, why: str = "") -> None:
    """``taken`` leave without a turn and go back to their authors:
    ``queue_cleared`` with the reason to the chat's audience, the composer
    fields to each author's sockets, and the undelivered card for a reason
    the server decided (always: the live frame can be lost; ``why``, the
    refusal's own sentence, on it only when it is a ``ChatCause``) or for a
    Stop's return an author has no socket to take. A card's answer among them gives its click back and goes
    nowhere else: back in a composer or on an undelivered card it would
    answer the reopened card a second time."""
    if not taken:
        return
    q = get(chat_id)
    end_items(taken, CANCELLED if reason == "cancel" else RETURNED, reason=reason)
    await q.drop_job(taken)
    await _reopen_cards(taken)
    by_author: dict[str, list[QueuedInput]] = {}
    for qi in taken:
        if not qi.item.card:
            by_author.setdefault(qi.author_sub, []).append(qi)
    returned = {sub: combined_fields(items) for sub, items in by_author.items() if sub}
    unreached = fan_out(chat_id, {"type": wire.QUEUE_CLEARED,
                                  "queue_ids": [qi.queue_id for qi in taken],
                                  "reason": reason},
                        authors={qi.author_sub for qi in taken}, returned_to=returned)
    from core.events.stream_pump import shelve_undelivered
    card = _CARD_REASONS.get(reason)
    for sub, items in by_author.items():
        if card:
            shelve_undelivered(chat_id, [qi.item for qi in items], reason=card,
                               why=why if isinstance(why, ChatCause) else "")
        elif reason in ("stopped", "revoked") and (not sub or sub in unreached):
            shelve_undelivered(chat_id, [qi.item for qi in items],
                               reason=wire.UNDELIVERED_STOPPED)
    logger.info("chat=%s: %s queued message(s) returned (%s)", chat_id[:8], len(taken), reason)


async def return_all(chat_id: str, reason: str, *, upto_seq: int | None = None,
                     ) -> list[QueuedInput]:
    """Return every waiting message (up to ``upto_seq`` when given)."""
    q = await loaded(chat_id)
    taken = q.take(None, upto_seq=upto_seq)
    await return_items(chat_id, taken, reason)
    return taken


def return_soon(chat_id: str, reason: str, *, items: list[QueuedInput] | None = None) -> None:
    """``return_all`` from synchronous code (a task of its own), or the
    return of ``items`` alone."""
    _spawn(return_all(chat_id, reason) if items is None else return_items(chat_id, items, reason))


async def cancel_own(chat_id: str, author_sub: str) -> list[QueuedInput]:
    """The person's own waiting messages, cancelled (Edit): their composer
    gets them back, nobody gets a card. A card's answer stays queued: it is
    not taken back."""
    q = await loaded(chat_id)
    taken = q.take(author_sub)
    answers = [qi for qi in taken if qi.item.card]
    if answers:
        q.put_back(answers)
        taken = [qi for qi in taken if not qi.item.card]
    await return_items(chat_id, taken, "cancel")
    return taken


async def drop_where(*, conn_id: str = "", author_sub: str = "", chat_id: str = "") -> None:
    """Messages that may no longer go out (the connection that queued them
    was closed for its session, or the person lost the chat): gone from the
    table and the registry, the chips cleared, nothing returned."""
    if not (conn_id or author_sub):
        return
    rows = await run_db(functools.partial(task_store.delete_chat_inputs_where,
                                          chat_id=chat_id, author_sub=author_sub,
                                          origin_conn=conn_id))
    by_chat: dict[str, list[str]] = {}
    for r in rows:
        by_chat.setdefault(r["chat_id"], []).append(r["queue_id"])
    for r in rows:
        if r["chat_id"] in _registry:
            _registry[r["chat_id"]]._dropped.add(r["queue_id"])
    for q in list(_registry.values()):
        if chat_id and q.chat_id != chat_id:
            continue
        gone = [qi for qi in q.items
                if (not conn_id or qi.origin_conn == conn_id)
                and (not author_sub or qi.author_sub == author_sub)]
        if gone:
            q._dropped.update(qi.queue_id for qi in gone if qi.queue_id)
            end_items(gone, DROPPED)
            ids = {id(qi) for qi in gone}
            q.items[:] = [qi for qi in q.items if id(qi) not in ids]
            known = by_chat.setdefault(q.chat_id, [])
            known.extend(qi.queue_id for qi in gone if qi.queue_id not in known)
            await _reopen_cards(gone)
    for cid, queue_ids in by_chat.items():
        await loaded(cid)   # the chat's audience
        fan_out(cid, {"type": wire.QUEUE_CLEARED, "queue_ids": queue_ids, "reason": "revoked"},
                authors=(author_sub,))


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------

@dataclass(eq=False)
class EndClaim:
    """A starter that waits for a chat's turn to end (a local resume) for
    ``person``: the chat's claim is taken at the pump's end, before the
    queue's delivery, as a hold that starts no turn, and kept in ``token``
    until the starter comes back for it or lets it go (``drop_end_claim``).
    A close that waits for the turn's end (``close_at_pump_end``) is told by
    ``taken`` once its claim was taken."""
    person: str
    token: object | None = None
    taken: Callable[[], None] | None = None


#: The starters waiting for each chat's pump to end, by chat.
_end_claims: dict[str, EndClaim] = {}
#: The closes waiting for each chat's pump to end, by chat: beside the
#: starter, never in its place.
_end_closes: dict[str, EndClaim] = {}


def claim_at_pump_end(chat_id: str, person: str) -> EndClaim:
    """Wait for ``chat_id``'s pump to end and take its claim then, for
    ``person``'s starter. One waiter per chat: a second one for the same
    person is the first, one for another person replaces it. No await."""
    held = _end_claims.get(chat_id)
    if held is None or held.person != person:
        if held is not None:
            drop_end_claim(chat_id, held)
        held = _end_claims[chat_id] = EndClaim(person)
    return held


def take_end_claim(chat_id: str, person: str) -> object | None:
    """The claim a pump's end took for ``person``, handed to them; None when
    none was taken. No await."""
    held = _end_claims.get(chat_id)
    if held is None or held.person != person or held.token is None:
        return None
    del _end_claims[chat_id]
    return held.token


def give_up_end_claim(chat_id: str, person: str) -> None:
    """``person`` waits no more: their waiter, and a claim their pump's end
    took, go (``drop_end_claim``). Another person's waiter stays. No await."""
    held = _end_claims.get(chat_id)
    if held is not None and held.person == person:
        drop_end_claim(chat_id, held)


def drop_end_claim(chat_id: str, held: EndClaim) -> None:
    """The waiter gave up: a claim its pump's end took goes to a close that
    waits for the same end (``close_at_pump_end``), else back, and what waits
    in the queue goes out as the next turn."""
    for waiters in (_end_claims, _end_closes):
        if waiters.get(chat_id) is held:
            del waiters[chat_id]
    if held.token is None:
        return
    closing = _end_closes.get(chat_id)
    if closing is not None and closing.token is None:
        closing.token, held.token = held.token, None
        if closing.taken is not None:
            closing.taken()
        return
    get(chat_id).release(held.token)
    held.token = None


def close_at_pump_end(chat_id: str, taken: Callable[[], None] | None = None) -> EndClaim:
    """Wait for ``chat_id``'s pump to end and take its claim then for a
    close of the chat's session, after a person's waiting starter
    (``claim_at_pump_end``) had its turn at it: ``taken`` is called when it
    was taken, and the closer takes the token or lets it go
    (``drop_end_claim``). One a chat: a later one takes the earlier one's
    place and the claim its pump's end took (``taken`` is called at once
    then), so the earlier one's drop gives nothing back. No await."""
    held = _end_closes.get(chat_id)
    new = _end_closes[chat_id] = EndClaim("", taken=taken)
    if held is not None:
        drop_end_claim(chat_id, held)   # after the new one is in: its claim goes there
    return new


def close_waits(chat_id: str) -> bool:
    """A close of the chat's session waits for its pump to end
    (``close_at_pump_end``): nothing more goes into that session, neither a
    producer's next turn nor a steer, so the pump ends and what waits starts
    the session the close leaves. No await."""
    return chat_id in _end_closes


def on_pump_end(chat_id: str, *, return_upto: int | None, viewers: bool) -> None:
    """A chat's active pump ended. When it ended other than cleanly, what
    was queued up to ``return_upto`` goes back to its authors; what is left
    (a message sent after the error or the Stop) is delivered as the next
    turn: after an attached viewer's own drain (``VIEWER_GRACE_S``), or at
    once with no viewer. A starter that waits for this end takes the chat's
    claim first (``claim_at_pump_end``), else a close that waits for it
    (``close_at_pump_end``), and the delivery waits for its release."""
    if frozen():
        return
    waiting = _end_claims.get(chat_id)
    if waiting is not None and waiting.token is None:
        waiting.token = get(chat_id).try_claim()   # a hold that starts no turn
    closing = _end_closes.get(chat_id)
    if closing is not None and closing.token is None:
        closing.token = get(chat_id).try_claim()   # None while the starter holds it
        if closing.token is not None and closing.taken is not None:
            closing.taken()
    _spawn(_after_pump_end(chat_id, return_upto=return_upto, viewers=viewers))


async def _after_pump_end(chat_id: str, *, return_upto: int | None, viewers: bool) -> None:
    try:
        if deleting(chat_id):
            return
        q = await loaded(chat_id)
        if return_upto is not None:
            await return_items(chat_id, q.take(None, upto_seq=return_upto), TURN_FAILED)
        if not q.items:
            return
        if viewers:
            await asyncio.sleep(VIEWER_GRACE_S)
        await deliver(chat_id)
    except Exception:
        logger.exception("chat=%s: the queue's delivery after the turn failed", chat_id[:8])


def arm(chat_id: str, *, delay: float = VIEWER_GRACE_S) -> None:
    """Deliver what the chat holds once no pump drives it (a message queued
    with no pump left to drain it, rows restored after a restart). The
    grace lets a viewer's socket re-register first; a card's answer, pressed
    on a live socket, passes none."""
    if frozen():
        return

    async def _later() -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await deliver(chat_id)
        except Exception:
            logger.exception("chat=%s: the queue's delivery failed", chat_id[:8])
    _spawn(_later())


# The open connections per person, for a re-check on demand.
_connections_by_user: dict[str, set[DashboardConnection]] = {}


def arm_for_author(author_sub: str) -> None:
    """A person's socket registered: the chats holding messages they queued
    are loaded and armed. A queue is otherwise armed at its chat's first
    touch, so a message that waited through a restart would wait until its
    author opened that chat."""
    if not author_sub:
        return

    async def _arm() -> None:
        from storage import database as task_store
        from storage.pg import run_db
        try:
            for row in await run_db(task_store.queued_chats_of, author_sub):
                await loaded(row["id"])
                arm(row["id"])
        except Exception:
            logger.exception("the queued chats of %s were not armed", author_sub[:8])
    _spawn(_arm())


def _driver_for(author_sub: str, items: list[QueuedInput]):
    """A connection object of ``author_sub`` to run their messages' turn
    as them: a live one (the connection that queued the first message
    first), else the object of the connection that queued it (closed, as a
    closed socket runs its kicked first turn headless), else None."""
    if not author_sub:
        return None
    origin = items[0].origin_conn if items else ""
    live = [c for c in _connections_by_user.get(author_sub, ())
            if not c._ended.is_set() and not c._closed_by_revalidation]
    for c in live:
        if c.notify_connection_id == origin:
            return c
    if live:
        return live[0]
    for qi in items:
        c = qi.conn
        if c is not None and not getattr(c, "_closed_by_revalidation", True):
            return c
    return None


async def deliver(chat_id: str) -> bool:
    """Send the chat's waiting messages as its next turn, as their author,
    with no socket driving it: the oldest message's author first, every one
    of their messages as one combined turn, through a connection object of
    that person (``_deliver_queued``: the sender's gates, the heal, the
    dashboard producer that drains the rest at its end). An author with no
    connection object waits for their next touch. True when a turn went
    out."""
    from core.events.stream_pump import _active_pumps
    if frozen() or deleting(chat_id):
        return False
    q = await loaded(chat_id)
    if getting_ready(chat_id):
        return False   # its first turn drains them; the warmup's end arms the rest
    for author in list(dict.fromkeys(qi.author_sub for qi in q.items)):
        live = _active_pumps.get(chat_id)
        if live is not None and not live.is_done:
            return False   # re-armed at that pump's end
        mine = q.of(author)
        if not mine:
            continue
        conn = _driver_for(author, mine)
        if conn is None:
            continue
        claim = q.try_claim(author)
        if claim is None:
            return False   # the holder's release re-arms what is left
        taken = q.take(author)
        outcome, why = DELIVERY_DEFERRED, ""
        try:
            outcome, why = await conn._deliver_queued(chat_id, taken)
        except Exception:
            logger.exception("chat=%s: the queued message's turn failed to start", chat_id[:8])
        finally:
            if outcome == DELIVERY_DEFERRED:
                q.put_back(taken)   # a cancellation mid-start included
                if any(qi.waiting for qi in taken):
                    fan_out_snapshot(chat_id)   # the chips say why they wait
            # A turn that could not start waits for the next pump end or
            # touch: its own release must not arm the same delivery again
            # (with another author waiting it would retry every 2 s).
            q.release(claim, rearm=outcome != DELIVERY_DEFERRED)
        if outcome == DELIVERY_SENT:
            return True
        if outcome == DELIVERY_GATED:
            logger.info("chat=%s: queued message(s) not sent: %s", chat_id[:8], why)
            await return_items(chat_id, taken, "drive_refused", why=why)
            continue
        logger.info("chat=%s: queued message(s) wait for the next turn "
                    "(%s)",
                    chat_id[:8], why or 'the turn could not start')
        return False
    return False

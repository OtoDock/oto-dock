"""A chat's pending wakes (``chats.pending_delegate_wake``): the delegate results
and notes that wait for its next turn, appended, claimed, dropped and listed for
the redelivery sweeps.

Part of the ``storage.database`` facade through ``storage.chat.db_chats``; import names from
``storage.database`` rather than this module directly. All functions are synchronous.
"""

import json
from collections.abc import Callable
from datetime import datetime, timezone

from storage.pg import get_conn

# A record that waits for the chat's next typed message (a concluded
# meeting's note): it never runs as a turn of its own, so the redelivery
# sweeps and a terminal's start leave it stored and only a typed turn takes
# it. A record without a kind is a wake the sweeps deliver.
WAKE_NOTE = "note"
#: A wake whose chat's computer was away past its day
#: (``services/remote/away_day.py``): no door starts it by itself any more,
#: and it rides the person's next message in its chat.
PAST_DAY = "past_day"
#: When the engine last refused the record's turn at its usage limit (an ISO
#: time): its person was told, and no door but the person's own turn offers
#: it again for a while, nor once its tries ran out (``refusal_holds``).
REFUSED = "refused"
#: When the record's turn last went out and ended before it answered anything
#: (an ISO time): a turn lost, failed at once or stopped, a frame the computer
#: did not answer. It counts one try as a refusal does and holds the record as
#: a refusal does (``refusal_holds``), and nobody is told.
UNANSWERED = "unanswered"


#: This process's start: the ``since`` of a record stored before records
#: kept one.
_BOOT_AT = datetime.now(timezone.utc).isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_note(record: dict) -> bool:
    return record.get("kind") == WAKE_NOTE


def past_its_day(record: dict) -> bool:
    """The record waits for the person's next message: its chat's computer
    was away past its day (``PAST_DAY``)."""
    return record.get(PAST_DAY) is True


def _offered(record: dict) -> bool:
    """A record a door may start by itself: a wake, not a note, not past
    its day."""
    return not _is_note(record) and not past_its_day(record)


def _record_of(item) -> dict | None:
    """One stored item as a record, None when it is none."""
    if isinstance(item, str):
        item = {"prompt": item}
    if not isinstance(item, dict):
        return None
    prompt = item.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        return None
    record: dict = {"prompt": prompt, "person": str(item.get("person") or ""),
                    "role": str(item.get("role") or ""), "by": str(item.get("by") or "")}
    if item.get("kind") == WAKE_NOTE:
        record["kind"] = WAKE_NOTE
    if item.get("cap"):
        record["cap"] = str(item["cap"])
    run_id = item.get("run_id")
    if isinstance(run_id, str) and run_id:
        record["run_id"] = run_id
    since = item.get("since")
    record["since"] = since if isinstance(since, str) and since else _BOOT_AT
    tries = item.get("tries")
    if isinstance(tries, int) and not isinstance(tries, bool) and tries > 0:
        record["tries"] = tries
    if item.get(PAST_DAY) is True and not _is_note(record):
        record[PAST_DAY] = True
    for mark in (REFUSED, UNANSWERED):
        at = item.get(mark)
        if isinstance(at, str) and at and not _is_note(record):
            record[mark] = at
    return record


def refusal_holds(record: dict, before: str, max_tries: int) -> bool:
    """The engine refused the record's turn (``REFUSED``), or its turn ended
    before it answered (``UNANSWERED``), after ``before`` (an ISO time), or
    its tries reached ``max_tries`` since: no door but a message in its chat
    offers it now."""
    at = max(record.get(REFUSED) or "", record.get(UNANSWERED) or "")
    return bool(at) and (at > before or int(record.get("tries") or 0) >= max_tries)


def refused_waits(chat_id: str) -> bool:
    """Whether a record whose turn the engine refused waits on the chat."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT pending_delegate_wake FROM chats WHERE id = %s", (chat_id,),
        ).fetchone()
    return any(r.get(REFUSED) for r in wake_records(row["pending_delegate_wake"] if row else ""))


def wake_records(raw: str) -> list[dict]:
    """The wake records of a ``pending_delegate_wake`` value, oldest first:
    ``{"prompt", "person", "role", "by", "since"}`` each, plus ``"kind"`` on
    a note (``WAKE_NOTE``), ``"cap"``, ``"run_id"`` (the run whose report it
    carries), ``"tries"`` (its failed tries), ``PAST_DAY``, ``REFUSED`` and
    ``UNANSWERED`` when set. A
    record of 2.0.0 and a plain string (the form 1.7.0 stored) read with no
    run, no tries and ``since`` this process's start; anything else is
    dropped."""
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    return [r for r in map(_record_of, items) if r is not None]


def new_record(wake_prompt: str, *, person: str = "", role: str = "", by: str = "",
               note: bool = False, cap: str = "", run_id: str = "") -> dict:
    """A record's first form, ``since`` now and no tries."""
    record = {"prompt": wake_prompt, "person": person or "", "role": role or "", "by": by or ""}
    if note:
        record["kind"] = WAKE_NOTE
    if cap:
        record["cap"] = cap
    if run_id:
        record["run_id"] = run_id
    record["since"] = _now()
    return record


def append_record_on(conn, chat_id: str, record: dict) -> bool:
    """The first store of ``record`` on ``conn``, inside the caller's
    transaction: refused (False) for a chat that is gone and for a second
    record of a run whose record is stored already."""
    row = conn.execute(
        "SELECT pending_delegate_wake FROM chats WHERE id = %s FOR UPDATE", (chat_id,),
    ).fetchone()
    if row is None:
        return False
    wakes = wake_records(row["pending_delegate_wake"])
    run_id = record.get("run_id") or ""
    if run_id and any(w.get("run_id") == run_id for w in wakes):
        return False
    wakes.append(record)
    conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                 (json.dumps(wakes), chat_id))
    return True


def append_pending_delegate_wake(chat_id: str, wake_prompt: str, *,
                                 person: str = "", role: str = "", by: str = "",
                                 note: bool = False, cap: str = "", run_id: str = "") -> bool:
    """The first store of a wake in the chat's durable replay store
    (``chats.pending_delegate_wake``: a JSON array of records, ``wake_records``):
    the person and role the delivery ran as, "" for no person, and for a
    wake that runs as nobody at its creator's role, that creator, so a
    replay reads their role again. ``note``: the record waits for the next
    typed message instead (``WAKE_NOTE``). ``cap``: the role work a capped
    session set up keeps (``auth/providers.work_cap``), stored as ``"cap"``
    only when set. ``run_id``: the run whose report it carries; a second
    record of the same run is refused. A record claimed and put back goes
    through ``put_back``, never here.
    Row-locked read-modify-write so two concurrent failed deliveries can't
    drop each other's wake.
    """
    if not wake_prompt:
        return False
    record = new_record(wake_prompt, person=person, role=role, by=by, note=note, cap=cap,
                        run_id=run_id)
    with get_conn() as conn:
        stored = append_record_on(conn, chat_id, record)
        conn.commit()
        return stored


def put_back(chat_id: str, records: list[dict]) -> bool:
    """Put claimed records back on the chat as they were: each keeps its
    keys (its run, ``since``, its tries), and the store stays oldest first.
    A record of a run whose record is stored already is not put back twice.
    True when one was stored."""
    back = [r for r in map(_record_of, records) if r is not None]
    if not back:
        return False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT pending_delegate_wake FROM chats WHERE id = %s FOR UPDATE", (chat_id,),
        ).fetchone()
        if row is None:
            conn.commit()
            return False
        wakes = wake_records(row["pending_delegate_wake"])
        runs = {w["run_id"] for w in wakes if w.get("run_id")}
        added = False
        for record in back:
            run_id = record.get("run_id") or ""
            if run_id in runs:
                continue
            if run_id:
                runs.add(run_id)
            wakes.append(record)
            added = True
        if added:
            wakes.sort(key=lambda w: w["since"])
            conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                         (json.dumps(wakes), chat_id))
        conn.commit()
        return added


def claim_pending_wake_records(chat_id: str, *, notes: bool = False,
                               wakes: bool = True,
                               take: Callable[[dict], bool] | None = None) -> list[dict]:
    """Atomically claim-and-clear the chat's pending wakes (``wakes``) and
    notes (``notes``), each with the person and role it was stored for
    (oldest first; ``[]`` when none); the records of the kind not asked for
    stay stored, in order, and so do those ``take`` refuses (the claimer's
    rule of whose records its turn may carry). One locked read-modify-write:
    exactly one of two racing claimers gets each record.
    """
    with get_conn() as conn:
        taken = claim_records_on(conn, chat_id, notes=notes, wakes=wakes, take=take)
        conn.commit()
    return taken


def claim_records_on(conn, chat_id: str, *, notes: bool = False, wakes: bool = True,
                     take: Callable[[dict], bool] | None = None) -> list[dict]:
    """``claim_pending_wake_records`` on ``conn``, inside the caller's
    transaction: the records go with its commit and stay with its rollback."""
    def _taken(r: dict) -> bool:
        return (notes if _is_note(r) else wakes) and (take is None or take(r))

    row = conn.execute(
        "SELECT pending_delegate_wake FROM chats WHERE id = %s FOR UPDATE",
        (chat_id,),
    ).fetchone()
    if row is None or not row["pending_delegate_wake"]:
        return []
    records = wake_records(row["pending_delegate_wake"])
    taken = [r for r in records if _taken(r)]
    kept = [r for r in records if not _taken(r)]
    conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                 (json.dumps(kept) if kept else "", chat_id))
    return taken


def claim_pending_delegate_wake(chat_id: str, *, notes: bool = False,
                                take: Callable[[dict], bool] | None = None) -> list[str]:
    """The prompts of :func:`claim_pending_wake_records`, for a claimer whose
    own turn carries them (it runs as its own person): the wakes, and with
    ``notes`` (a typed turn, or a drop) the notes too, those ``take``
    allows."""
    return [w["prompt"] for w in claim_pending_wake_records(chat_id, notes=notes, take=take)]


def claim_pending_notes(chat_id: str, *, take: Callable[[dict], bool] | None = None) -> list[str]:
    """The notes waiting for this chat's next typed message, claimed (those
    ``take`` allows); its wakes stay stored for their own delivery."""
    return [w["prompt"] for w in claim_pending_wake_records(chat_id, notes=True, wakes=False,
                                                            take=take)]


def _wake_of(wake: dict, person: str) -> bool:
    return person in (wake["person"], wake["by"])


def pending_wake_agents_of(person: str) -> list[str]:
    """The agents whose chats hold a stored wake ``person`` runs as or
    scheduled."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent, pending_delegate_wake FROM chats WHERE pending_delegate_wake <> ''"
        ).fetchall()
    return sorted({r["agent"] for r in rows
                   if any(_wake_of(w, person) for w in wake_records(r["pending_delegate_wake"]))})


def drop_pending_wakes_of(person: str, agents: list[str] | None) -> int:
    """Remove the stored wakes ``person`` runs as or scheduled from the chats
    of ``agents`` (every agent for None), the other wakes kept in order.
    Returns how many went."""
    q = "SELECT id, pending_delegate_wake FROM chats WHERE pending_delegate_wake <> ''"
    params: tuple = ()
    if agents is not None:
        q += " AND agent = ANY(%s)"
        params = (list(agents),)
    dropped = 0
    with get_conn() as conn:
        for r in conn.execute(q + " FOR UPDATE", params).fetchall():
            wakes = wake_records(r["pending_delegate_wake"])
            kept = [w for w in wakes if not _wake_of(w, person)]
            if len(kept) == len(wakes):
                continue
            dropped += len(wakes) - len(kept)
            conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                         (json.dumps(kept) if kept else "", r["id"]))
        conn.commit()
    return dropped


def keep_past_day(chat_id: str) -> int:
    """The chat's computer was away past its day: each of its wakes is
    marked ``PAST_DAY`` and stays stored, in order, for the person's next
    message there. One locked read-modify-write. Returns how many were
    marked now."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT pending_delegate_wake FROM chats WHERE id = %s FOR UPDATE", (chat_id,),
        ).fetchone()
        records = wake_records(row["pending_delegate_wake"]) if row else []
        marked = 0
        for record in records:
            if _offered(record):
                record[PAST_DAY] = True
                marked += 1
        if marked:
            conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                         (json.dumps(records), chat_id))
        conn.commit()
    return marked


def list_chats_with_due_wakes(before: str, max_tries: int) -> list[dict]:
    """The chats holding a wake (not a note, not past its day) stored before
    ``before`` (an ISO time) with fewer than ``max_tries`` failed tries, and
    refused by the engine, if it was, before ``before`` too
    (``refusal_holds``): the bounded retry's candidates, each as
    ``list_chats_with_pending_wakes`` lists it."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, agent, user_sub, session_id, execution_target, pending_delegate_wake "
            "FROM chats WHERE pending_delegate_wake <> ''").fetchall()
    out: list[dict] = []
    for r in rows:
        row = dict(r)
        if any(_offered(w) and w["since"] <= before and w.get("tries", 0) < max_tries
               and not refusal_holds(w, before, max_tries)
               for w in wake_records(row.pop("pending_delegate_wake"))):
            out.append(row)
    return out


def list_chats_with_pending_wakes(execution_target: str | None = None,
                                  session_ids: list[str] | tuple[str, ...] = (), *,
                                  every: bool = False) -> list[dict]:
    """Chats holding undelivered delegate wakes (see
    ``append_pending_delegate_wake``). ``execution_target`` scopes the list to
    one machine's chats (satellite-reconnect redelivery): pinned to it, or
    running one of ``session_ids`` (the sessions the platform holds there; a
    chat with an empty target). None = all — the startup sweep. ``every``:
    each chat whose store is not empty, its wakes past their day and its
    notes too (the boot's set-aside). Claiming stays per-chat and atomic, so
    this list is a candidate set, not a lock."""
    q = ("SELECT id, agent, user_sub, session_id, execution_target, pending_delegate_wake "
         "FROM chats WHERE pending_delegate_wake <> ''")
    params: tuple = ()
    if execution_target:
        q += " AND (execution_target = %s OR session_id = ANY(%s))"
        params = (execution_target, list(session_ids))
    with get_conn() as conn:
        rows = conn.execute(q, params).fetchall()
    # A chat holding notes alone, or wakes past their day, has nothing for a
    # sweep to deliver.
    out: list[dict] = []
    for r in rows:
        row = dict(r)
        if any(every or _offered(w) for w in wake_records(row.pop("pending_delegate_wake"))):
            out.append(row)
    return out

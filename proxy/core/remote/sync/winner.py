"""Whose bytes win when the platform's copy of a file and a machine's differ, and
whether the loser is kept: pure functions over hashes, times and names, asked by the
merge, a read, a live report and a delete. Nothing here reads a disk, a store or a
machine."""

from collections.abc import Collection
from dataclasses import dataclass

from core import layout

# Two cross-host mtimes are "un-orderable" if they fall within this margin
# (after clock-offset adjustment): network/heartbeat jitter could flip them, so
# nothing is ordered by them and the platform stays live.
CLOCK_JITTER_MARGIN_SECONDS = 2.0


@dataclass(frozen=True)
class Keep:
    """The loser that is kept in the recover bin: whose copy it is
    (``platform`` or ``satellite``), the bin's reason, and the username slug of
    its writer (None: nobody is named, and the teller finds who may hear of it).
    ``free_only``: the copy takes the bin's free room alone and pushes no older
    copy out (``loser_to_keep`` says which). ``based``: a copy the two sides last
    held was known, the bin's mark of the kept row."""
    side: str
    reason: str
    notify: str | None = None
    free_only: bool = False
    based: bool = False


def platform_clock(machine_mtime: float, clock_offset: float | None) -> float | None:
    """A machine's epoch mtime in the platform's clock. ``clock_offset`` =
    ``proxy_utc − satellite_utc`` (from the heartbeat). ``None`` if no offset yet."""
    if clock_offset is None:
        return None
    return machine_mtime + clock_offset


def platform_wins(platform_mtime: float, machine_mtime: float, clock_offset: float | None) -> bool:
    """True if the platform copy should stay live on a both-changed divergence.

    Newest-wins by offset-adjusted epoch mtime; un-orderable (within the jitter
    margin, or no offset yet) → the platform (deterministic, never a coin-flip).
    Epoch mtime is timezone-immune; the offset only corrects genuine wall-clock skew.
    """
    adjusted = platform_clock(machine_mtime, clock_offset)
    return adjusted is None or adjusted <= platform_mtime + CLOCK_JITTER_MARGIN_SECONDS


# A save that never reached a machine (``loser_to_keep``'s ``missed_save``): the
# machine changed the file as the save came (it refused the save, or its report of
# the change came first), or the push failed.
REFUSED, FAILED = "refused", "failed"


def loser_to_keep(author: str | None, writer: str, platform_won: bool, *, based: bool, personal: bool,
                  missed_save: str = "", first_keep: bool = False) -> Keep:
    """The copy that loses when both sides changed a file since the two last held
    one, or when no copy is known to be common: always kept. Its name is its own
    writer's: the platform copy's last author (``author``) when it loses, the
    machine copy's writer (``writer``) when it does; None when nobody is named.
    ``based``: a copy the two last held is known. ``personal``: the file is in a
    person's folder.

    ``missed_save``: the platform copy is a save that never reached the machine,
    ``REFUSED`` or ``FAILED``: it decides the room alone, and its writer is told
    as any loser's.

    The bin's room: with no common copy known, a copy no keep took before (one
    known person's own two versions, or a file of a person's folder, with no
    missed save) takes free room alone, so a first contact's many copies push no
    older copy out. Every other loser makes room for itself, as it always did.
    ``first_keep``: a copy of a kind no keep took before by its path (a ``config/``
    edit a merge pushes over), with the same room."""
    first_kept_here = first_keep or (not missed_save and (personal or (bool(author) and author == writer)))
    free_only = not based and first_kept_here
    if platform_won:
        return Keep("satellite", "conflict", writer or None, free_only=free_only, based=based)
    return Keep("platform", "conflict", author or None, free_only=free_only, based=based)


def report_is_older(received: int, push_landed_at: int) -> bool:
    """Whether a machine's report was made before it was given the platform's
    copy: the ack of that push was received after the report (``landing.receipt``).
    The program queues its reports and its acks in one order, and reports no path
    a push wrote while it looked, so the machine holds the platform's copy."""
    return push_landed_at > received


# What a machine's report of a write is to the platform's copy (``live_write``).
IN_STEP, ECHO, LANDS, CROSSED = "in step", "echo", "lands", "crossed"


def live_write(report_hash: str, platform_hash: str | None, base_hash: str | None, *,
               machine_mtime: float | None = None, platform_mtime: float = 0.0,
               deleted_at: float | None = None, clock_offset: float | None = None,
               removed_there: float | None = None) -> str:
    """``IN_STEP``: both sides hold the reported bytes. ``ECHO``: they are the
    copy the two last held, which the platform has changed (or deleted) since: the
    machine has nothing new, so the platform's copy stands. ``LANDS``: the machine's
    change. ``CROSSED``: a change over a platform copy changed since the two last
    held that the clocks do not put after it (``platform_wins``, by the report's
    time ``machine_mtime`` and the copy's ``platform_mtime``), or of a file the
    platform deleted (``deleted_at``, its record's time) that does not outlive the
    delete (``outlives_delete``). A report that names no time is never after
    either. The two crossed, and their compare decides, never the report's arrival."""
    if report_hash == platform_hash:
        return IN_STEP
    if base_hash is not None and report_hash == base_hash:
        return ECHO
    if platform_hash and overwrites_unseen(platform_hash, base_hash) and (
            machine_mtime is None or platform_wins(platform_mtime, machine_mtime, clock_offset)):
        return CROSSED
    if not platform_hash and deleted_at is not None and (machine_mtime is None or not outlives_delete(
            report_hash, base_hash, machine_mtime, deleted_at, clock_offset, removed_there=removed_there)):
        return CROSSED
    return LANDS


def overwrites_unseen(platform_hash: str, base_hash: str | None) -> bool:
    """Whether a machine's write replaces a platform copy it never held: the
    platform's copy changed since the copy the two last held (``base_hash``,
    None for none). No copy here is nothing to replace."""
    return bool(platform_hash) and platform_hash != base_hash


# A scope that loses this many of its files at once, at least half of them, looks
# like a lost folder rather than a turn's work. One with this many and none left
# is a lost folder too.
LOST_FOLDER_FILES = 50
EMPTIED_FOLDER_FILES = 5


def scope_of(rel_path: str) -> str:
    """The folder whose files a loss is counted in: ``workspace``, ``knowledge``,
    ``config`` or one person's ``users/<name>``."""
    parts = rel_path.split("/")
    return "/".join(parts[:2]) if parts[0] == layout.USERS and len(parts) > 1 else parts[0]


def looks_like_a_lost_folder(lost: int, tracked: int, left: int) -> bool:
    """Whether ``lost`` of a scope's ``tracked`` files gone at once, ``left`` of them
    still there, is the shape of a lost folder (an unmounted disk, a folder moved
    away) more often than of a person's deletes."""
    return (left == 0 and tracked >= EMPTIED_FOLDER_FILES) or (
        lost >= LOST_FOLDER_FILES and lost * 2 >= tracked)


def machine_holds_ours(machine_hash: str | None, base_hash: str | None,
                       unlanded: Collection[str] = ()) -> bool:
    """Whether the machine's copy is one the platform gave it: the copy the two
    last held, or the bytes of a push of the platform's that got no answer
    (``unlanded``). Its one wrong answer: a person there who returns the file to
    exactly those bytes before the next merge has the return undone."""
    return bool(machine_hash) and (machine_hash == base_hash or machine_hash in unlanded)


def machine_copy_stays(kept_safe: bool, asked: bool, holds_ours: bool) -> bool:
    """Whether a merge's delete leaves a machine's copy where it is. It goes when
    nothing is lost with it: it is in the recover bin (``kept_safe``), or somebody
    asked for the delete and the copy is the platform's own (``machine_holds_ours``)."""
    return not kept_safe and (not asked or not holds_ours)


def machine_delete_removes(platform_hash: str | None, base_hash: str | None) -> bool:
    """Whether a file gone from a machine goes from the platform too: the
    platform's copy is the one the machine last held, so the machine knew what
    it removed."""
    return base_hash is not None and platform_hash == base_hash


def outlives_delete(machine_hash: str | None, base_hash: str | None, machine_mtime: float,
                    deleted_at: float, clock_offset: float | None, *,
                    removed_there: float | None = None, unlanded: Collection[str] = ()) -> bool:
    """Whether a machine's copy of a file the platform deleted at ``deleted_at``
    is a file of its own, and adopted: the delete stands otherwise.

    ``removed_there``: the delete the machine itself reported or made
    (``landing.note_removed_there``). When it is this one, the file was gone there,
    and what is there now was made since, whatever its clock says. The bytes of a
    push that got no answer (``unlanded``) are the platform's own, whatever their
    clock says. Else the clocks say: made provably after the delete. Within the
    margin they cannot be ordered, and a copy the platform never gave it
    (``machine_holds_ours``; ``machine_hash`` None when the content was not read)
    is not risked for it."""
    if removed_there is not None and removed_there == deleted_at:
        return True
    if machine_hash is not None and machine_hash in unlanded:
        return False
    adjusted = platform_clock(machine_mtime, clock_offset)
    if adjusted is None:
        return False
    if adjusted > deleted_at + CLOCK_JITTER_MARGIN_SECONDS:
        return True
    return (machine_hash is not None and not machine_holds_ours(machine_hash, base_hash, unlanded)
            and adjusted >= deleted_at - CLOCK_JITTER_MARGIN_SECONDS)

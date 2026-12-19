"""A draft's name, claimed before its call starts by the details file it
will fill (``clip.draft.json`` beside ``clip.mp4``): two drafts at once never
share one, a draft never replaces another's details, and a call gives back
only its own claim.

Named ``_vg_*`` like its siblings: a multi-file MCP's siblings stay cached in
``sys.modules`` under their own names, so a generic name could meet another
MCP's file.
"""

import contextlib
import itertools
import json
import logging
import os
import secrets
import time
from pathlib import Path

logger = logging.getLogger("video-gen")

# The longest deadline a call or a job has: past it nothing is left that
# holds a claim.
CLAIM_SECONDS = 1800.0


def _draft_file(clip_path: str) -> str:
    """The draft's details file beside its clip: ``clip.mp4`` → ``clip.draft.json``."""
    return os.path.splitext(clip_path)[0] + ".draft.json"


def _numbered(path: str):
    """``path``, then ``path-2``, ``path-3`` ..."""
    stem, ext = os.path.splitext(path)
    yield path
    for n in itertools.count(2):
        yield f"{stem}-{n}{ext}"


def _claim_draft(path: str, *, replace: bool = True) -> tuple[str, str]:
    """The name a draft takes, claimed before its call starts by the details
    file it will fill: two drafts at once never share one, and a draft never
    replaces another's details. ``replace``: a clip that is no draft may be
    replaced under the name itself, as by every call that saves there. With
    the name, the call's own token: it gives back only its own claim."""
    token = secrets.token_hex(8)
    for candidate in _numbered(path):
        if os.path.exists(candidate) and not (replace and candidate == path):
            continue
        try:
            os.makedirs(os.path.dirname(candidate) or ".", exist_ok=True)
            _free_stale_claim(_draft_file(candidate))
            with open(_draft_file(candidate), "x") as claim:
                json.dump({_CLAIMED_AT: time.time(), _CLAIM: token}, claim)
            return candidate, token
        except FileExistsError:
            continue
    raise AssertionError("the names never end")


_CLAIMED_AT = "claimed_at"
_CLAIM = "claim"


def _claim_age(details: str) -> float | None:
    """How many seconds a claim has stood, None for a draft's own details and
    for no file at all. A claim cut short before it was written is empty."""
    try:
        text, written = Path(details).read_text(), os.path.getmtime(details)
        info = json.loads(text) if text else {}
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("draft_id") or not (_CLAIMED_AT in info or not text):
        return None
    since = info.get(_CLAIMED_AT)
    return time.time() - (since if isinstance(since, (int, float)) else written)


def _free_stale_claim(details: str) -> None:
    """Remove a claim whose call is over: it was killed, or it would have
    given the name back. The file is moved aside first and put back when it is
    no stale claim, so of two calls that meet one stale claim neither removes
    the other's. Not so with a third call on the name in the same instant, or
    where a file cannot have a second name: a claim can stay aside then, and
    two drafts can save under one name. A claim's time runs on while its
    computer sleeps, so it can also read as stale before its call is over."""
    age = _claim_age(details)
    if age is None or age <= CLAIM_SECONDS:
        return
    aside = f"{details}.{os.getpid()}.{time.monotonic_ns()}"
    with contextlib.suppress(OSError):
        os.rename(details, aside)
        age = _claim_age(aside)
        if age is None or age <= CLAIM_SECONDS:
            try:
                os.link(aside, details)
            except OSError as e:
                logger.warning("A draft's details file could not be put back and is left as %s: %s", aside, e)
                raise
        os.remove(aside)


def _drop_claim(clip_path: str, token: str) -> None:
    """Give a claimed name back: its call saved no draft. Only the claim
    this call wrote: another call may hold the name since this one's claim
    stood past its time."""
    details = _draft_file(clip_path)
    if _claim_age(details) is None:
        return
    try:
        info = json.loads(Path(details).read_text() or "{}")
    except (OSError, ValueError):
        return
    if isinstance(info, dict) and info.get(_CLAIM) == token:
        with contextlib.suppress(OSError):
            os.remove(details)

"""What an agent reads when the platform refuses a tool's call.

Shared by the first-party tools: each keeps a byte-for-byte copy as
``_refusal.py`` beside its server (``proxy/tests/mcp/test_refusal.py`` holds the
copies equal). A refusal reads as what was not done, then the platform's own
sentence for why and what to do (the route's ``detail``), else one of three
fixed sentences. Never the raw answer around it: an agent passes what it reads
on to a person.
"""

from __future__ import annotations

import re
from typing import Any

# When the route gave no sentence of its own.
NOT_ACCEPTED = "One of the values was not accepted. Check them and call again."
NOT_FINISHED = "The platform could not finish it. Try again in a moment."
NO_REASON = "The platform gave no reason. Tell the person it was refused."
# A call that starts work (a delegation, a run, an agent, a phone call, a
# check's run, a meeting) the platform failed on: the work may have begun, so
# a second call could start it twice.
MAY_HAVE_BEEN_DONE = "The platform failed while it worked on this. It may have been done. Look before you call again."

# A machine's code (``tunnel-no-response``, ``path-not-allowlisted``): never
# words for the agent.
_CODE = re.compile(r"[a-z0-9.:]*[-_][a-z0-9_.:-]*")


def _words(value: Any) -> str:
    """A route's text that reads as words, "" for none and for a code."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if _CODE.fullmatch(text) else text


def _of_object(detail: dict) -> str:
    """An object's sentence (its ``message``, else its ``error`` when it is
    words), with the names it lists that the sentence does not say."""
    said = _words(detail.get("message")) or _words(detail.get("error"))
    names = [n for v in detail.values() if isinstance(v, list) for n in v if isinstance(n, str) and n]
    left = [n for n in names if n not in said]
    if left:
        said = f"{said.rstrip('.')}: {', '.join(left)}" if said else ", ".join(left)
    return said


def reason_of(status: int, body: Any, *, starts_work: bool = False) -> str:
    """The platform's sentence in a refusal's body (``detail``, else
    ``error``, when it is words or an object), else the fixed sentence for
    ``status``. ``starts_work``: the call starts work, so a failure says it
    may have been done."""
    said = ""
    if isinstance(body, dict):
        for key in ("detail", "error"):
            value = body.get(key)
            said = _of_object(value) if isinstance(value, dict) else _words(value)
            if said:
                break
    if said:
        return said if said.endswith((".", "!", "?")) else said + "."
    if status == 422:
        return NOT_ACCEPTED
    if status >= 500:
        return MAY_HAVE_BEEN_DONE if starts_work else NOT_FINISHED
    return NO_REASON


def refused(what: str, response: Any, *, starts_work: bool = False) -> str:
    """``what`` was not done, then why. ``response`` is the platform's
    answer (an ``httpx.Response``, or anything with ``status_code`` and
    ``json()``). A call that starts work and may have been done says that
    alone, never that it was not done."""
    try:
        body = response.json()
    except (ValueError, AttributeError):
        body = None
    reason = reason_of(int(getattr(response, "status_code", 0) or 0), body, starts_work=starts_work)
    if reason == MAY_HAVE_BEEN_DONE:
        return reason
    return f"{what.strip()} {reason}" if what.strip() else reason

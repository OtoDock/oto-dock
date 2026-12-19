"""The command check as a function of one call.

The check judges a tool call from its text: a shell command, a patch, a
file tool's path, a judge's git command, a path a hook is asked to resolve.
Its time follows that text, so it never runs on the server's event loop: the
server packs a ``Call``, hands it to a reader (``core/check_pool.py``) and
awaits an ``Answer``. This module is the contract between the two: what a
call and an answer hold, how each crosses, the one reading (``read``) and
the words of every refusal.

The rule, in five sentences:

1. The check never reads on the server's loop.
2. The reader answers within its limit, counted in its own processor
   seconds. A reading past it is stopped and the call is refused.
3. When no reader is free in time, the call is refused.
4. A kit of hostile shapes holds the others (``tests/auth/test_check_time.py``).
5. Every failure is a refusal: nothing but a whole answer from the check
   itself allows a call. A failed answer is closed in every field
   (``sealed``), so no caller can read one as an allow.

This module imports nothing of the check at its top: ``read`` imports the
readers in its body, and the check itself imports this module.

A call crosses as a pickle: the server makes every frame, and both ends are
the same code of the same start. An answer crosses as one JSON object, read
field by field, so a reader that a hostile text subverted can hand the
server nothing but plain values.
"""

from __future__ import annotations

import json
import logging
import math
import pickle
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from auth.security_context import SecurityContext
from core.events import tool_roles

if TYPE_CHECKING:
    from auth.path_policy import PathDecision

logger = logging.getLogger("otodock.check")

# --- The questions ------------------------------------------------------------

ACCESS = "access"        # a tool call's access: ``auth.path_policy.check_tool_access``
GIT_READ = "git_read"    # a judge's git command: ``auth.git_reads.git_read_refusal``
PATH = "path"            # one path a hook judges: ``auth.check_paths.judge``
PATHS = "paths"          # a batch of them
QUESTIONS = frozenset({ACCESS, GIT_READ, PATH, PATHS})

# --- The failures -------------------------------------------------------------
# The reader's own, then the pool's. An answer with any of them allows nothing.

LATE = "late"                    # the reading passed its limit
MEMORY = "memory"                # the reading met the reader's memory wall
RAISED = "raised"                # the reading raised anything else
BUSY = "busy"                    # no reader came free in time
PAUSED = "paused"                # the session spent its allowance
NO_WORKER = "no_worker"          # no reader lives
WORKER_ENDED = "worker_ended"    # the reader ended by itself with the call in hand
WRONG_ID = "wrong_id"            # an answer of another call
FRAME = "frame"                  # a frame that could not be made, sent or read
#: The check's own refusal of a shell's command past the door's size
#: (``over_door``), and the failure of an answer too long to send back
#: (``check_worker`` past its longest frame).
SIZE = "size"
FAILURES = frozenset({LATE, MEMORY, RAISED, BUSY, PAUSED, NO_WORKER, WORKER_ENDED, WRONG_ID, FRAME, SIZE})

# --- The numbers --------------------------------------------------------------

#: A shell's command past this many bytes of UTF-8 is refused before it is
#: read: no system runs a longer line.
COMMAND_MAX_BYTES = 1024 * 1024
#: The longest path a hook's request field carries, and a batch's item count.
PATH_FIELD_MAX_CHARS = 32 * 1024
BATCH_MAX_ITEMS = 256
#: The server ends a reader this many limits after it handed the frame
#: over, by the clock, and the call then answers ``late``.
OUTER_BOUND_LIMITS = 3.0
#: An ``access`` or a ``git_read`` call waits for a reader for the outer
#: bound and this long, a path question for ``PATH_QUEUE_S``: by the clock,
#: from the call's arrival, the wait for the session's own slot included.
QUEUE_GRACE_S = 2.0
PATH_QUEUE_S = 8.0
#: A session's calls that may wait for its own reading in flight.
SESSION_WAITING_MAX = 64
#: A reader's wall: its own address space after its warm-up and this much.
MEMORY_WALL_EXTRA_BYTES = 128 * 1024 * 1024
#: A reader that holds more than this many times its memory at the start,
#: after a reading, is replaced.
MEMORY_KEPT_FACTOR = 2.0
#: A reader raises its own score for the system's memory killer to this, so
#: a system short of memory ends a reader before the server or a session.
OOM_SCORE_ADJ = 500
#: At most this many times the readers' count may be ended and not yet
#: gone. Past it no successor starts.
ENDED_NOT_GONE_FACTOR = 2
#: The start waits this long for a first reader, then serves without one.
START_WAIT_S = 30.0
#: With no reader for this long, the admins are told once.
NO_WORKER_NOTICE_S = 60.0
#: The queue serves first the session whose readings took the least
#: processor time in this many seconds.
FAIR_WINDOW_S = 60.0
#: A session's readings may take this many limits of processor time in any
#: window of limits by the clock, and are then paused for the pause's limits.
#: A reading that ended a reader counts as a whole limit.
ALLOWANCE_LIMITS = 2.0
ALLOWANCE_WINDOW_LIMITS = 6.0
ALLOWANCE_PAUSE_LIMITS = 3.0
#: The mark of a reader's environment: ``config`` reads it.
WORKER_ENV = "OTODOCK_CHECK_WORKER"
#: The mark of a reader whose server took itself out of reach of ``/proc``:
#: the reader does too, as it starts.
OUT_OF_REACH_ENV = "OTODOCK_CHECK_OUT_OF_REACH"
#: The 503's word when no reader lives: the hook script holds such a call.
UNAVAILABLE_ERROR = "check-unavailable"

# --- The sentences ------------------------------------------------------------
# What a person and an agent read. A shell tool's sentence names the command
# and says what to do. Any other tool's, and a route's with no tool, names
# the call. A pause's sentence says how long the pause is (``pause_words``).

_ADVICE = " Split it into shorter commands, or put it in a script file."
LATE_SENTENCE = "This command took too long to check, so it was not run." + _ADVICE
SIZE_SENTENCE = "This command is too long to check, so it was not run." + _ADVICE
BUSY_SENTENCE = "OtoDock is checking other commands, so this one was not run. Wait a few seconds before you try it again."
UNAVAILABLE_SENTENCE = ("OtoDock cannot check commands right now, so this one was not run. "
                        "If it happens again, stop and tell an admin.")
PAUSED_SENTENCE = "This chat's commands took too long to check. Wait {wait}, then send shorter commands."
LATE_CALL_SENTENCE = "This call took too long to check, so it was not run."
SIZE_CALL_SENTENCE = "This call is too long to check, so it was not run."
BUSY_CALL_SENTENCE = "OtoDock is checking other calls, so this one was not run. Wait a few seconds before you try it again."
UNAVAILABLE_CALL_SENTENCE = ("OtoDock cannot check calls right now, so this one was not run. "
                             "If it happens again, stop and tell an admin.")
PAUSED_CALL_SENTENCE = "This chat's calls took too long to check. Wait {wait} before you try again."
#: A pause this long or longer is said in whole minutes.
_MINUTES_FROM_S = 90

_PREFIXES = {tool_roles.POSIX: "Bash denied: ", tool_roles.POWERSHELL: "PowerShell denied: "}
_PATCH_PREFIX = "apply_patch denied: "


def pause_words(limit_s: float | None = None) -> str:
    """How long a paused session waits, as its sentence says it: the pause
    at the limit this install sets (``ALLOWANCE_PAUSE_LIMITS`` limits), in
    seconds, and in whole minutes from ``_MINUTES_FROM_S`` seconds up. Never
    shorter than the pause is: an agent that waits as long as the sentence
    says is read again."""
    if limit_s is None:
        import config
        limit_s = config.COMMAND_CHECK_LIMIT_S
    seconds = math.ceil(ALLOWANCE_PAUSE_LIMITS * limit_s)
    if seconds < _MINUTES_FROM_S:
        return f"{seconds} seconds"
    return f"{math.ceil(seconds / 60)} minutes"


def sentence(failure: str, tool_name: str = "") -> str:
    """The refusal's words for ``failure``, with the tool's own prefix where
    the check gives one. ``tool_name`` is ``""`` for a route with no tool.
    ``SIZE`` gives the door's sentence to a shell and the call's to any
    other tool. An unknown failure reads as a check that cannot run: a
    failure is never an allow."""
    shell = tool_roles.role_of(tool_name) == tool_roles.SHELL
    if failure in (LATE, MEMORY):
        words = LATE_SENTENCE if shell else LATE_CALL_SENTENCE
    elif failure == SIZE:
        words = SIZE_SENTENCE if shell else SIZE_CALL_SENTENCE
    elif failure == BUSY:
        words = BUSY_SENTENCE if shell else BUSY_CALL_SENTENCE
    elif failure == PAUSED:
        words = (PAUSED_SENTENCE if shell else PAUSED_CALL_SENTENCE).format(wait=pause_words())
    else:
        words = UNAVAILABLE_SENTENCE if shell else UNAVAILABLE_CALL_SENTENCE
    if shell:
        return _PREFIXES.get(tool_roles.dialect_of(tool_name), "") + words
    if tool_roles.payload_of(tool_name) == tool_roles.PATCH:
        return _PATCH_PREFIX + words
    return words


# --- The call and the answer --------------------------------------------------

@dataclass(frozen=True)
class Call:
    """One question for the check. ``access`` reads ``tool_name``,
    ``tool_input`` and ``cwd``, ``git_read`` reads ``command``, and the path
    questions read ``items``: plain objects whose keys ``auth/check_paths.py``
    owns."""

    question: str
    context: SecurityContext
    tool_name: str = ""
    tool_input: Any = None
    cwd: str | None = None
    command: str = ""
    items: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Decision:
    """The check's answer to an ``access`` call: ``PathDecision``'s fields,
    with the rewritten input as the keys that changed (``updated``), or as
    the whole input when a key left (``replaces``)."""

    allowed: bool
    reason: str = ""
    permission_tier: str = ""
    destructive: bool = False
    updated: dict[str, Any] | None = None
    replaces: bool = False


@dataclass(frozen=True)
class Answer:
    """What a reading answers. ``failure`` is empty only when the check
    itself answered: then ``decision`` and ``new_plan_file`` hold an
    ``access`` call's answer, ``refusal`` a ``git_read``'s, ``results`` a
    path question's (plain objects, one an item, ``auth/check_paths.py``'s
    keys). ``cpu_s`` and ``rss_kb`` are what the reading cost its reader.

    An answer with a failure is closed in every field before a caller gets
    it (``sealed``): its decision refuses with the failure's sentence, its
    ``refusal`` is that sentence, and each of its results refuses."""

    failure: str = ""
    decision: Decision | None = None
    new_plan_file: str | None = None
    refusal: str = ""
    results: tuple[dict[str, Any], ...] = ()
    cpu_s: float = 0.0
    rss_kb: int = 0

    def path_decision(self, tool_name: str, tool_input: Any) -> PathDecision:
        """An ``access`` answer as the ``PathDecision`` the check gave, the
        rewritten input put back from ``tool_input``. A failed reading, or an
        answer that holds no decision, is a refusal with its sentence."""
        from auth.path_policy import PathDecision
        if self.failure or self.decision is None:
            return PathDecision(False, sentence(self.failure or FRAME, tool_name))
        d = self.decision
        updated: dict[str, Any] | None = None
        if d.updated is not None:
            base = tool_input if isinstance(tool_input, dict) and not d.replaces else {}
            updated = {**base, **d.updated}
        return PathDecision(d.allowed, d.reason, d.permission_tier, d.destructive, updated)


def kind_of(call: Call) -> str:
    """What a log line may say of ``call``: its question and what the
    server derives from its tool's name (the tool's role and its payload's
    kind), never the name, which is the session's own text."""
    if not call.tool_name:
        return f"{call.question} with no tool"
    role = tool_roles.role_of(call.tool_name) or "unknown"
    return f"{call.question}, {role} tool, {tool_roles.payload_of(call.tool_name) or 'no'} payload"


def over_door(command: object) -> bool:
    """Whether a shell's command is past the door's size
    (``COMMAND_MAX_BYTES`` of UTF-8). The one place that holds the size: the
    check refuses such a command before it reads it, and ``needs_reading``
    says it needs no reader."""
    if not isinstance(command, str) or len(command) * 4 <= COMMAND_MAX_BYTES:
        return False
    return len(command) > COMMAND_MAX_BYTES or len(command.encode("utf-8", "surrogatepass")) > COMMAND_MAX_BYTES


# The payloads whose text the check reads.
_READ_PAYLOADS = frozenset({tool_roles.COMMAND, tool_roles.URL, tool_roles.PATCH,
                            tool_roles.FILE_PATH, tool_roles.SEARCH_PATH})


def needs_reading(tool_name: str, tool_input: Any) -> bool:
    """Whether an ``access`` call's answer depends on a reading of its text.
    False only where ``check_tool_access`` answers before it reads a value of
    the input: a name that begins with ``mcp__``, a declared tool whose
    payload is no command, patch, file path, search path or address and that
    takes no glob pattern, and a shell's command past the door's size.

    The caller then asks the check where it stands and takes its answer
    (``check_pool.read`` does): nothing but the check allows or refuses a
    call."""
    name = tool_name or ""
    if name.startswith("mcp__"):
        return False
    role = tool_roles.role_of(name)
    if not role:
        return True
    if role == tool_roles.SHELL:
        return not over_door(tool_roles.payload_value(name, tool_input))
    if role == tool_roles.GLOB:
        return True
    return tool_roles.payload_of(name) in _READ_PAYLOADS


def _same(tool_input: dict[str, Any], key: str, value: Any) -> bool:
    """Whether the input holds ``value`` under ``key`` already. The identity
    test comes first: a rewrite copies every other value by reference, and a
    file's content of megabytes is not compared letter by letter."""
    if key not in tool_input:
        return False
    return tool_input[key] is value or tool_input[key] == value


def _decision_of(decision: PathDecision, tool_input: Any) -> Decision:
    updated = decision.updated_input
    replaces = False
    changed: dict[str, Any] | None = None
    if updated is not None:
        if isinstance(tool_input, dict) and set(updated) >= set(tool_input):
            changed = {k: v for k, v in updated.items() if not _same(tool_input, k, v)}
        else:
            changed, replaces = dict(updated), True
    return Decision(decision.allowed, decision.reason, decision.permission_tier, decision.destructive,
                    changed, replaces)


def read(call: Call) -> Answer:
    """The reading itself: the check's own answer to ``call``, with no limit
    and no reader around it. It raises what the check raises: the caller
    (a reader under its guard, the suite's reader) owns the refusal."""
    if call.question == ACCESS:
        from auth.path_policy import check_tool_access
        # The door stands before every reading: no reader is handed a
        # command the check refuses for its size.
        if (tool_roles.role_of(call.tool_name) == tool_roles.SHELL and isinstance(call.tool_input, dict)
                and over_door(tool_roles.payload_value(call.tool_name, call.tool_input))):
            return Answer(decision=Decision(False, sentence(SIZE, call.tool_name)))
        decision, new_plan_file = check_tool_access(call.tool_name, call.tool_input, call.context, cwd=call.cwd)
        return Answer(decision=_decision_of(decision, call.tool_input), new_plan_file=new_plan_file)
    if call.question == GIT_READ:
        from auth import git_reads
        return Answer(refusal=git_reads.git_read_refusal(call.command))
    if call.question in (PATH, PATHS):
        from auth import check_paths
        return Answer(results=tuple(check_paths.judge(call.question, call.context, call.items)))
    raise ValueError(f"no such question: {call.question!r}")


def read_or_refuse(call: Call) -> Answer:
    """``read``, with every failure as a refusal: the memory wall as
    ``memory``, anything else the reading raises as ``raised``."""
    try:
        return read(call)
    except MemoryError:
        return Answer(failure=MEMORY)
    except Exception as exc:  # noqa: BLE001  # every failure of a reading is a refusal
        logger.error("check: a %s reading raised %s at %s", call.question, type(exc).__name__, _where(exc))
        return Answer(failure=RAISED)


def _where(exc: BaseException) -> str:
    """Where ``exc`` was raised, as ``file:line``. Never its message: a
    reading's error can quote the text it read."""
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is None:
        return "?"
    return f"{tb.tb_frame.f_code.co_filename.rsplit('/', 1)[-1]}:{tb.tb_lineno}"


# --- A failed answer is closed ------------------------------------------------

#: A path question's result that refuses, with every key of a result.
_CLOSED_RESULT: dict[str, Any] = {
    "access_path": "", "allowed": False, "error": "", "path_ref_kind": "", "path_ref_value": "",
    "is_remote_pull": False, "is_remote_push": False, "sandbox_relative": "", "protected": False,
    "role_allowed": False, "role_reason": "",
}


def closed(call: Call, failure: str) -> Answer:
    """The answer to ``call`` for a reading that failed: every field
    refuses, with the failure's sentence as the reason. An ``access``
    answer's decision is a refusal, a ``git_read``'s ``refusal`` is the
    sentence, and a path question has one refusing result an item."""
    words = sentence(failure, call.tool_name)
    if call.question == ACCESS:
        return Answer(failure=failure, decision=Decision(False, words))
    if call.question == GIT_READ:
        return Answer(failure=failure, refusal=words)
    return Answer(failure=failure, results=tuple(
        {**_CLOSED_RESULT, "error": words, "role_reason": words} for _ in call.items))


def sealed(call: Call, answer: Answer) -> Answer:
    """``answer`` as a caller may have it. One with a failure is closed in
    every field (``closed``), whatever else it held. One with none must
    hold what its question answers with, or it is a ``frame`` failure: an
    ``access`` answer a decision, a path question one result an item, each
    with its two verdicts as true or false."""
    failure = answer.failure
    if not failure:
        if call.question == ACCESS:
            whole = answer.decision is not None
        elif call.question == GIT_READ:
            whole = True
        else:
            whole = len(answer.results) == len(call.items) and all(
                isinstance(result.get("allowed"), bool) and isinstance(result.get("role_allowed"), bool)
                for result in answer.results)
        if whole:
            return answer
        failure = FRAME
    shut = closed(call, failure if failure in FAILURES else FRAME)
    return Answer(failure=shut.failure, decision=shut.decision, refusal=shut.refusal, results=shut.results,
                  cpu_s=answer.cpu_s, rss_kb=answer.rss_kb)


def queue_limit_s(question: str, limit_s: float) -> float:
    """How long a call may wait for a reader, by the clock."""
    if question in (PATH, PATHS):
        return PATH_QUEUE_S
    return OUTER_BOUND_LIMITS * limit_s + QUEUE_GRACE_S


# --- The frame ----------------------------------------------------------------

def pack_call(call_id: int, limit_s: float, call: Call) -> bytes:
    """A call's frame: its id, its limit in processor seconds and the call."""
    return pickle.dumps((call_id, float(limit_s), call), protocol=pickle.HIGHEST_PROTOCOL)


def unpack_call(frame: bytes) -> tuple[int, float, Call]:
    """A frame the server made, read by its own reader. Never for bytes of
    any other origin: a pickle runs what it names."""
    # The server made this frame and wrote it to its own child's pipe.
    call_id, limit_s, call = pickle.loads(frame)
    if not isinstance(call_id, int) or not isinstance(limit_s, float) or not isinstance(call, Call):
        raise ValueError("not a call's frame")
    return call_id, limit_s, call


def pack_answer(call_id: int, answer: Answer) -> bytes:
    """An answer's frame: one JSON object that repeats the call's id, in
    UTF-8, so an answer takes no more bytes for a text it carries than the
    request that brought the text did."""
    d = answer.decision
    body = {
        "id": call_id,
        "failure": answer.failure,
        "decision": None if d is None else {
            "allowed": d.allowed, "reason": d.reason, "permission_tier": d.permission_tier,
            "destructive": d.destructive, "updated": d.updated, "replaces": d.replaces,
        },
        "new_plan_file": answer.new_plan_file,
        "refusal": answer.refusal,
        "results": list(answer.results),
        "cpu_s": answer.cpu_s,
        "rss_kb": answer.rss_kb,
    }
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")


def _typed(body: Mapping[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    value = body.get(key)
    # A bool is an int to Python and never a count or a number here.
    if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
        raise ValueError(f"an answer's {key} is not as the contract says")
    return value


def unpack_answer(frame: bytes) -> tuple[int, Answer]:
    """An answer's frame, read field by field. Anything that is not the
    contract's shape raises ``ValueError``, which the pool answers as a
    ``frame`` failure: a reader's bytes never allow a call by a shape the
    server did not expect."""
    try:
        body = json.loads(frame.decode("utf-8", "surrogatepass"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError("an answer's frame is no JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("an answer's frame is no object")
    call_id = _typed(body, "id", int)
    failure = _typed(body, "failure", str)
    if failure and failure not in FAILURES:
        raise ValueError("an answer names a failure the contract does not hold")
    raw = body.get("decision")
    decision: Decision | None = None
    if raw is not None:
        if not isinstance(raw, dict):
            raise ValueError("an answer's decision is no object")
        updated = raw.get("updated")
        if updated is not None and not isinstance(updated, dict):
            raise ValueError("an answer's updated input is no object")
        decision = Decision(
            allowed=_typed(raw, "allowed", bool), reason=_typed(raw, "reason", str),
            permission_tier=_typed(raw, "permission_tier", str), destructive=_typed(raw, "destructive", bool),
            updated=updated, replaces=_typed(raw, "replaces", bool),
        )
    plan = body.get("new_plan_file")
    if plan is not None and not isinstance(plan, str):
        raise ValueError("an answer's plan file is no text")
    results = _typed(body, "results", list)
    if not all(isinstance(item, dict) for item in results):
        raise ValueError("an answer's results are no objects")
    # What a reading cost is counted against its session: a cost that is no
    # time (not finite, under nothing, past a float) is no answer.
    try:
        cost = float(_typed(body, "cpu_s", (int, float)))
    except OverflowError:
        raise ValueError("an answer's cost is no time") from None
    if not math.isfinite(cost) or cost < 0:
        raise ValueError("an answer's cost is no time")
    return call_id, Answer(
        failure=failure, decision=decision, new_plan_file=plan, refusal=_typed(body, "refusal", str),
        results=tuple(results), cpu_s=cost, rss_kb=_typed(body, "rss_kb", int),
    )

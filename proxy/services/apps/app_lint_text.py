"""What every static check of an app reads: the finding and what the app
declares, the comment and string scanners, and the bounded matchers that keep
a crafted file linear (``app_lint``'s docstring has the rules they keep).
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from itertools import islice
from typing import cast

# The bounds that keep a crafted file linear: the matches a rule examines in
# one file, the findings it reports there, the brace-matched bodies a file
# may open and how far one may run.
MAX_CANDIDATES = 5000
MAX_FINDINGS_PER_RULE = 50
MAX_BODY_SCANS = 50
BODY_WINDOW = 20000
SERVE_WINDOW = 200_000
MAX_SERVE_OBJECTS = 4
IMPORT_REACH = 600
# The candidates that each start a scan of their own in Python (an argument,
# an answer's call, the call a leak sits in) and the stops one such scan
# walks: a few hundred calls in a file, a few dozen brackets in one call.
MAX_READS = 500
MAX_CALL_STOPS = 64
# The brackets, quotes and commas one brace match or one object literal's
# top level walks.
MAX_BODY_STOPS = 2000
MAX_SERVE_STOPS = 10000
# A finding's severity: a release with a FAIL never ships.
FAIL = "fail"
WARN = "warn"


@dataclass
class Finding:
    rule: str
    severity: str  # FAIL | WARN
    file: str
    line: int
    message: str

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Declared:
    """What app.json declares, as the rules need it."""
    action_ids: set[str] = field(default_factory=set)
    feeds: set[str] = field(default_factory=set)
    methods: set[str] = field(default_factory=set)
    egress: set[str] = field(default_factory=set)
    handlers: set[str] = field(default_factory=set)
    # The buttons that act for the agent with no floor, in manifest order.
    unfloored: list[str] = field(default_factory=list)
    # The buttons that send a list of edits and that outside people may
    # press (a list button's floor is the contributor's unless raised).
    open_lists: list[str] = field(default_factory=list)
    # A tool button's file fields, ``(action id, "read" | "write")``, and the
    # folders the app declares for each mode (``files``): a field with no
    # folder of its mode is refused at every press.
    file_fields: list[tuple[str, str]] = field(default_factory=list)
    folders: dict[str, list[str]] = field(default_factory=dict)


def _file_modes(schema) -> list[str]:
    """The modes of a schema's file fields, top level and in a list's
    operations, each once, in order."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    fields = [p for p in (props or {}).values() if isinstance(p, dict)] if isinstance(props, dict) else []
    for p in list(fields):
        items = p.get("items") if p.get("type") == "array" else None
        for variant in (items.get("oneOf") or []) if isinstance(items, dict) else []:
            inner = variant.get("properties") if isinstance(variant, dict) else None
            fields += [q for q in (inner or {}).values() if isinstance(q, dict)] if isinstance(inner, dict) else []
    return list(dict.fromkeys(p["file"] for p in fields if p.get("file") in ("read", "write")))


def _folders(block) -> dict[str, list[str]]:
    block = block if isinstance(block, dict) else {}
    return {mode: [x for x in (block.get(mode) or []) if isinstance(x, str)] for mode in ("read", "write")}


def declared_from_actions(actions_json: str) -> Declared:
    from auth import roles
    from services.apps.manifest import ACTING_ACTION_TYPES, has_list
    d = Declared()
    try:
        actions = json.loads(actions_json or "[]")
    except ValueError:
        actions = []
    for a in actions if isinstance(actions, list) else []:
        if not isinstance(a, dict):
            continue
        if a.get("id"):
            d.action_ids.add(str(a["id"]))
            # A raw template document may still spell the default floor.
            if a.get("type") == "mcp_tool" and has_list(a):
                if a.get("min_role") == roles.EXTERNAL:
                    d.open_lists.append(str(a["id"]))
            elif a.get("type") in ACTING_ACTION_TYPES and a.get("min_role") in (None, roles.VIEWER,
                                                                                roles.NO_ACCESS):
                d.unfloored.append(str(a["id"]))
        if a.get("type") == "mcp_tool" and a.get("id"):
            d.file_fields += [(str(a["id"]), mode) for mode in _file_modes(a.get("args_schema"))]
        if a.get("type") == "data_feed" and a.get("feed"):
            d.feeds.add(str(a["feed"]))
        if a.get("type") == "platform" and a.get("method"):
            d.methods.add(str(a["method"]))
    return d


def declared_from_doc(doc: dict) -> Declared:
    """From a raw ``app.json`` that has not been validated against an agent
    (a template folder before its agent exists): the same sets the client
    and server rules need, read off the document."""
    d = declared_from_actions(json.dumps(doc.get("actions") or []))
    d.egress = {h for h in (doc.get("egress") or []) if isinstance(h, str)}
    d.folders = _folders(doc.get("files"))
    handlers_doc = doc.get("handlers")
    h = handlers_doc if isinstance(handlers_doc, dict) else {}
    d.handlers = (set(h.get("on_schedule") or {}) | set(h.get("on_trigger") or [])
                  | set(h.get("on_event") or {}))
    inbound_doc = doc.get("inbound")
    inbound = inbound_doc if isinstance(inbound_doc, dict) else {}
    d.handlers |= {cast("str", spec.get("handler")) for spec in inbound.values()
                   if isinstance(spec, dict) and isinstance(spec.get("handler"), str)}
    return d


def declared_from_manifest(m) -> Declared:
    """From a validated ``app_deploy.Manifest``."""
    d = declared_from_actions(m.actions_json)
    with contextlib.suppress(ValueError):
        d.egress = {h for h in json.loads(m.egress_json or "[]") if isinstance(h, str)}
    with contextlib.suppress(ValueError):
        d.folders = _folders(json.loads(m.files_json or "{}"))
    try:
        h = json.loads(m.handlers_json or "{}")
    except ValueError:
        h = {}
    if isinstance(h, dict):
        d.handlers = (set(h.get("on_schedule") or {}) | set(h.get("on_trigger") or [])
                      | set(h.get("on_event") or {}))
    # An inbound hook's handler is a route too.
    try:
        inbound = json.loads(getattr(m, "inbound_json", "") or "{}")
    except ValueError:
        inbound = {}
    if isinstance(inbound, dict):
        d.handlers |= {cast("str", spec.get("handler")) for spec in inbound.values()
                       if isinstance(spec, dict) and isinstance(spec.get("handler"), str)}
    return d


# ── comments ────────────────────────────────────────────────────────────────

# One pass over strings and comments in source order: a string is kept
# whole (so the ``//`` of a URL and a ``/*`` inside a quoted path are never
# comments), a line comment ends at the newline (so a ``/*`` inside it never
# opens a block), a block comment ends at its ``*/``. Written as a scan
# rather than a regex: an opener with no closer made the regex rescan to
# the end of the file from every later opener, hours of CPU for a crafted
# page at the size cap. An unterminated opener is plain text, as it was.


# The openers a comment scan looks for: the quotes, and the two comment
# openers; a kind that failed to close for the rest of the text drops out, so
# a crafted file of unclosed openers is passed over by the regex, not one
# Python step per opener.
_JS_OPENER_SETS: dict[tuple[bool, bool], re.Pattern] = {
    (tick, block): re.compile("[\"']" + ("|`" if tick else "") + ("|/[/*]" if block else "|//"))
    for tick in (True, False) for block in (True, False)}
# Where a string's scan stops: an escape, its own quote, and for the two
# one-line quotes a raw newline.
_STRING_STOPS = {'"': re.compile(r'[\\"\n]'), "'": re.compile(r"[\\'\n]"),
                 "`": re.compile(r"[\\`]")}


def _blank(seg: str) -> str:
    """``seg`` with every character but a newline turned to a space (one
    string operation per line, never one per character)."""
    return "\n".join(" " * len(part) for part in seg.split("\n"))


def _string_end(text: str, i: int, quote: str, limit: int | None = None) -> int:
    """The index after the string that opens at ``text[i]``, or -1 when it
    never closes before ``limit`` (a ``"`` or ``'`` string also ends,
    unclosed, at a raw newline; a backslash escapes any one character)."""
    stops = _STRING_STOPS[quote]
    end = len(text) if limit is None else min(len(text), limit)
    j = i + 1
    while True:
        m = stops.search(text, j, end)
        if m is None:
            return -1
        c = m.group()
        if c == "\\":
            j = m.start() + 2
            continue
        return m.end() if c == quote else -1


def _strip_html_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    while True:
        a = text.find("<!--", i)
        b = text.find("-->", a + 4) if a >= 0 else -1
        if b < 0:
            break
        out += [text[i:a], _blank(text[a:b + 3])]
        i = b + 3
    out.append(text[i:])
    return "".join(out)


def _strip_js_comments(text: str) -> str:
    if "//" not in text and "/*" not in text:
        return text
    n = len(text)
    out: list[str] = []
    last = i = 0
    # A scan that failed from one opener fails from every later opener of
    # the same kind before the point it reached (the escapes parse alike
    # from there), so each failure is paid once.
    failed_until = {'"': -1, "'": -1, "`": -1, "/*": -1}
    while True:
        openers = _JS_OPENER_SETS[(failed_until["`"] < n, failed_until["/*"] < n)]
        m = openers.search(text, i)
        if m is None:
            break
        i = m.start()
        c = text[i]
        if c == "/":
            nxt = text[i + 1:i + 2]
            end = -1
            if nxt == "/":
                end = text.find("\n", i)
                end = n if end < 0 else end
            elif nxt == "*" and i >= failed_until["/*"]:
                close = text.find("*/", i + 2)
                if close < 0:
                    failed_until["/*"] = n
                else:
                    end = close + 2
            if end < 0:
                i += 1
                continue
            out += [text[last:i], _blank(text[i:end])]
            last = i = end
            continue
        if i < failed_until[c]:
            i += 1
            continue
        end = _string_end(text, i, c)
        if end < 0:
            nl = text.find("\n", i)
            failed_until[c] = n if c == "`" or nl < 0 else nl
            i += 1
            continue
        i = end
    out.append(text[last:])
    return "".join(out)


def strip_comments(text: str, html: bool) -> str:
    """The same text with every comment blanked, newlines kept, so a line
    number in the result is a line number in the file."""
    if html:
        text = _strip_html_comments(text)
    return _strip_js_comments(text)


_SCRIPT_OPEN = re.compile(r"<script\b[^<>]*>", re.I)
_SCRIPT_CLOSE = re.compile(r"</script", re.I)
# An ``on*`` attribute: a space before it (the engine skips a run of letters
# at once) and a bounded name.
_HANDLER_ATTR = re.compile(r"\son[a-z]{1,32}\s{0,64}=\s{0,64}([\"'])", re.I)


def script_view(src: str) -> str:
    """An HTML page with everything but its scripts blanked (the bodies of
    its ``<script>`` elements and its ``on*`` handler attributes), lengths
    and newlines kept: the JavaScript rules read code, never the page's
    prose ("please confirm (by replying)", "location = Berlin")."""
    ranges: list[tuple[int, int]] = []
    pos = 0
    for m in _SCRIPT_OPEN.finditer(src):
        if m.start() < pos:
            continue
        close = _SCRIPT_CLOSE.search(src, m.end())
        pos = close.start() if close else len(src)
        ranges.append((m.end(), pos))
    for m in _HANDLER_ATTR.finditer(src):
        close_at = src.find(m.group(1), m.end())
        if close_at < 0:
            break
        ranges.append((m.end(), close_at))
    out: list[str] = []
    last = 0
    for a, b in sorted(ranges):
        if b <= last:
            continue
        a = max(a, last)
        out += [_blank(src[last:a]), src[a:b]]
        last = b
    out.append(_blank(src[last:]))
    return "".join(out)


# ── positions, bounds and findings ──────────────────────────────────────────


class _Lines:
    """Line numbers of one text: rules ask in rising order, so each answer
    counts only the newlines since the last one."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._pos = 0
        self._line = 1

    def at(self, pos: int) -> int:
        if pos < self._pos:
            self._pos, self._line = 0, 1
        self._line += self._text.count("\n", self._pos, pos)
        self._pos = pos
        return self._line


# The row that follows a rule's fill in one file.
_MORE_IN_FILE = "More rows like these in this file. Fix the ones above, then check again."


class _Rows:
    """The findings of one file: a row said once per line, at most
    ``MAX_FINDINGS_PER_RULE`` per rule, and one ``<rule>.more`` row (of the
    rule's severity, so a cut fail still refuses) when the rule finds more."""

    def __init__(self, file: str, text: str) -> None:
        self.file = file
        self.lines = _Lines(text)
        self.rows: list[Finding] = []
        self._counts: dict[str, int] = {}
        self._seen: set[tuple[str, int, str]] = set()

    def add(self, rule: str, severity: str, pos: int, message: str) -> bool:
        """Record a finding at offset ``pos``; False once ``rule`` is past
        its fill (the caller stops looking)."""
        if self._counts.get(rule, 0) > MAX_FINDINGS_PER_RULE:
            return False
        return self.add_line(rule, severity, self.lines.at(pos), message)

    def add_line(self, rule: str, severity: str, line: int, message: str) -> bool:
        """``add`` for a finding whose line is known."""
        n = self._counts.get(rule, 0)
        if n > MAX_FINDINGS_PER_RULE:
            return False
        if (rule, line, message) in self._seen:
            return True
        if n == MAX_FINDINGS_PER_RULE:
            self._counts[rule] = n + 1
            self.rows.append(Finding(f"{rule}.more", severity, self.file, line, _MORE_IN_FILE))
            return False
        self._seen.add((rule, line, message))
        self._counts[rule] = n + 1
        self.rows.append(Finding(rule, severity, self.file, line, message))
        return True


def _after_word(text: str, i: int) -> bool:
    """Whether a word character stands right before ``text[i]`` (where a
    leading ``\\b`` would not match)."""
    return i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_")


def _after_ident(text: str, i: int) -> bool:
    """Whether an identifier character, a dot or a ``$`` stands right before
    ``text[i]``: the match is a method or a longer name, never the call."""
    return i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_.$")


_GUARDS = {"word": _after_word, "ident": _after_ident}


# The literals a pattern cannot match without: a text that holds none of
# them skips the pattern's scan (a substring search costs a fraction of a
# regex pass, and most rules find nothing in most files).
_NEEDLES: dict[re.Pattern, tuple[str, ...]] = {}


def _needs(pattern: re.Pattern, *needles: str) -> re.Pattern:
    """Register ``needles`` for ``pattern``; a case-blind pattern's are
    looked for in the lowered text."""
    _NEEDLES[pattern] = tuple(n.lower() for n in needles) if pattern.flags & re.I else needles
    return pattern


def _hits(pattern: re.Pattern, text: str, guard: str = "") -> Iterator[re.Match]:
    """``pattern``'s matches in ``text``, at most ``MAX_CANDIDATES``
    examined, without the ones ``guard`` (``word`` or ``ident``) refuses."""
    needles = _NEEDLES.get(pattern)
    if needles:
        hay = text.lower() if pattern.flags & re.I else text
        if not any(n in hay for n in needles):
            return
    check = _GUARDS.get(guard)
    for m in islice(pattern.finditer(text), MAX_CANDIDATES):
        if check is not None and check(text, m.start()):
            continue
        yield m


_BRACE_STOPS = re.compile(r"[{}\"'`]")


def _matched_body(text: str, start: int, window: int, stops: int = MAX_BODY_STOPS) -> str | None:
    """The brace-matched body that opens at ``text[start]``, strings
    skipped, or None when it does not close within ``window`` characters
    and ``stops`` braces and quotes."""
    limit = min(len(text), start + window)
    depth = 0
    i = start
    for _ in range(stops):
        m = _BRACE_STOPS.search(text, i, limit)
        if m is None:
            return None
        c, j = m.group(), m.start()
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:j + 1]
        else:
            end = _string_end(text, j, c, limit)
            if end < 0:
                return None
            i = end
            continue
        i = j + 1
    return None


def _body_after(text: str, start: int) -> str:
    """The brace-matched body that opens at ``text[start]``, or its first
    2,000 characters when it does not close nearby."""
    body = _matched_body(text, start, BODY_WINDOW)
    return body if body is not None else text[start:start + 2000]


_CALL_STOPS = re.compile(r"[()\[\]{}]")


def _call_rest(text: str, i: int, reach: int = 2000) -> str:
    """The arguments of the call whose ``(`` ends right before ``text[i]``,
    up to its closing parenthesis, at most ``reach`` characters and
    ``MAX_CALL_STOPS`` brackets."""
    end = min(len(text), i + reach)
    depth = 0
    for m in islice(_CALL_STOPS.finditer(text, i, end), MAX_CALL_STOPS):
        if m.group() in "([{":
            depth += 1
        elif depth == 0:
            return text[i:m.start()]
        else:
            depth -= 1
    return text[i:end]

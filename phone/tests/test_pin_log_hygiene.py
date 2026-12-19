"""Log hygiene: DTMF digits, PINs and dialed numbers never reach the log.

Source-level check (the test_grep_no_voice_strings convention): the files
that touch keypad digits or PIN values must not format them into any string
— one stray ``{digit!r}`` puts PIN material into the rotating log file.
"""

import ast
import pathlib
import re

_PHONE = pathlib.Path(__file__).resolve().parent.parent

FILES = (
    "telephony/twilio_media.py",
    "telephony/dtmf_detect.py",
    "telephony/ami_events.py",
    "telephony/transfer.py",
    "pipeline/pin_gate.py",
    "pipeline/call_control.py",
    "calls/pin_failures.py",
    "calls/twilio_http.py",
)

# Any f-string / format interpolation of these identifiers is a leak. A
# channel name carries the dialled number, a transfer target's number is
# the colleague's, and an unlabelled target's label IS its number
# (``transfer.loggable_label`` is what a log line may name).
BANNED = (
    "{digit", "{new", "{entered", "{candidate", "{expected",
    "{ch", "{pin}", "{pin!", "{pin:", "{self.route.pin",
    "{route.pin", "digits)", "% digit", "% pin",
    "{self._channel", "{dialable(", "{number", "{entry.label",
    "{target.get('number')", "{target.get(\"number\")",
)


def test_no_digit_or_pin_interpolation_anywhere():
    for rel in FILES:
        src = (_PHONE / rel).read_text(encoding="utf-8")
        for token in BANNED:
            # ``"".join(digits)`` is the value flowing to compare_digest —
            # allow it only outside string literals by banning the
            # interpolated forms, which all start with '{' or '%'.
            if token == "digits)":
                continue
            assert token not in src, f"{rel} interpolates {token!r}"


def test_twilio_dtmf_log_carries_no_value():
    src = (_PHONE / "telephony/twilio_media.py").read_text(encoding="utf-8")
    for line in src.splitlines():
        if "logger." in line and "DTMF" in line:
            # The literal word "digit" is fine; interpolating the variable
            # (any brace right of "DTMF") is not.
            assert "{" not in line.split("DTMF", 1)[1], line


# The same values as lazy logging arguments: ``logger.info("%s", pin)`` leaks
# what ``f"{pin}"`` would. Every positional argument after the message and
# every value of an ``extra=`` mapping counts: one that opens with a banned
# expression, as the f-string bans read, and one holding a banned name
# anywhere (``self.state.pin``, ``str(digit)``, ``"".join(digits)``).
_LOG_CALLS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
_LEADING = (
    "digit", "new", "entered", "candidate", "expected", "ch", "self.route.pin",
    "route.pin", "self._channel", "self._target_channel(", "dialable(", "number", "entry.label",
    "target.get('number')",
)
_NAMES_ANYWHERE = ("digit", "entered", "candidate", "expected", "number", "dialable")
_EXACT_ANYWHERE = {"pin", "_channel"}


def _log_calls(tree):
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOG_CALLS):
            yield node


def _lazy_log_args(call):
    first = 1 if call.func.attr == "log" else 0
    yield from call.args[first + 1:]
    for kw in call.keywords:
        if kw.arg == "extra" and isinstance(kw.value, ast.Dict):
            yield from kw.value.values


def _banned_in(expr):
    text = ast.unparse(expr)
    if text == "pin" or text.startswith(_LEADING):
        return text
    for n in ast.walk(expr):
        ident = n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else None
        if ident and (ident in _EXACT_ANYWHERE or ident.lstrip("_").startswith(_NAMES_ANYWHERE)):
            return ident
        if isinstance(n, ast.Constant) and n.value == "number":
            return "'number'"
    return None


def test_no_digit_or_pin_in_lazy_log_arguments():
    for rel in FILES:
        tree = ast.parse((_PHONE / rel).read_text(encoding="utf-8"))
        for call in _log_calls(tree):
            for arg in _lazy_log_args(call):
                hit = _banned_in(arg)
                assert hit is None, f"{rel}:{arg.lineno} logs {ast.unparse(arg)!r} ({hit})"


def test_twilio_dtmf_lazy_log_carries_no_value():
    tree = ast.parse((_PHONE / "telephony/twilio_media.py").read_text(encoding="utf-8"))
    for call in _log_calls(tree):
        msg = call.args[0] if call.args else None
        if isinstance(msg, ast.Constant) and isinstance(msg.value, str) and "DTMF" in msg.value:
            # A placeholder right of "DTMF" would carry the value.
            assert "%" not in msg.value.split("DTMF", 1)[1], msg.value


def test_the_lazy_argument_guard_catches_the_forms_it_names():
    for src in ('logger.info("x %s", pin)', 'logger.info("x %s", self.state.pin)',
                'logger.warning("x %s", str(digit))', 'logger.info("x %s", "".join(digits))',
                'logger.info("x %s", channel)', 'logger.info("x", extra={"n": entered})',
                'logger.log(20, "x %s", target.get("number"))'):
        call = next(_log_calls(ast.parse(src)))
        assert any(_banned_in(a) for a in _lazy_log_args(call)), src
    call = next(_log_calls(ast.parse('logger.info("x %s %s", peer_addr, len(channel))')))
    assert not any(_banned_in(a) for a in _lazy_log_args(call))


def test_call_registration_log_carries_no_number(caplog):
    """The dialed number is personal data — it lives on the call record,
    never in the log line."""
    import logging

    from calls.call_manager import CallManager
    with caplog.at_level(logging.INFO, logger="call_manager"):
        call = CallManager().register_call("+15559998888", "say hi")
    assert call.phone_number == "+15559998888"
    assert call.call_id in caplog.text
    assert "9998888" not in caplog.text


# A phone number in any module of the phone service, at every level a log file
# keeps (the file handler takes the configured level, debug included): an
# argument named exactly for a number, or a string key of that name, is a
# number unless it passes through the mask that keeps its country and its last
# two digits. Exact names: ``phone_route_id`` and the like are logged on purpose.
_NUMBER_NAMES = {"phone", "did", "phone_number", "caller_phone", "number", "to_number", "from_number"}
_MASKS = {"loggable_number", "loggable_label"}


def _a_mask(node) -> bool:
    return isinstance(node, ast.Call) and (getattr(node.func, "id", None) in _MASKS
                                           or getattr(node.func, "attr", None) in _MASKS)


def _names_a_number(expr):
    """The number an expression names, or None. A mask's call passes whole."""
    if _a_mask(expr):
        return None
    ident = expr.id if isinstance(expr, ast.Name) else expr.attr if isinstance(expr, ast.Attribute) else None
    if ident in _NUMBER_NAMES:
        return ident
    if isinstance(expr, ast.Constant) and expr.value in _NUMBER_NAMES:
        return repr(expr.value)
    for child in ast.iter_child_nodes(expr):
        hit = _names_a_number(child)
        if hit:
            return hit
    return None


def _logged_values(call):
    """What a log call writes: its lazy arguments, its ``extra=`` values and the
    values of an f-string message."""
    yield from _lazy_log_args(call)
    first = 1 if call.func.attr == "log" else 0
    msg = call.args[first] if len(call.args) > first else None
    if isinstance(msg, ast.JoinedStr):
        yield from (v.value for v in msg.values if isinstance(v, ast.FormattedValue))


def _phone_modules():
    for path in sorted(_PHONE.rglob("*.py")):
        rel = path.relative_to(_PHONE).as_posix()
        if rel.startswith("tests/") or "/tests/" in rel or rel.startswith(("venv/", ".venv/")):
            continue
        yield rel, path


def test_no_log_line_names_a_phone_number_whole():
    hits = []
    for rel, path in _phone_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in _log_calls(tree):
            for value in _logged_values(call):
                hit = _names_a_number(value)
                if hit:
                    hits.append(f"{rel}:{value.lineno} logs {ast.unparse(value)!r} ({hit})")
    assert not hits, hits


# What a call said, in any module of the phone service: a log line never
# carries an argument named exactly for the call's outcome or its summary,
# the agent's words about the call that its record keeps. A call's ending
# word (``call_outcome``: "hangup", "transferred") is logged on purpose.
_CALL_WORDS_NAMES = {"outcome", "summary"}


def _names_the_calls_words(expr):
    """The name of a call's words an expression carries, or None."""
    ident = expr.id if isinstance(expr, ast.Name) else expr.attr if isinstance(expr, ast.Attribute) else None
    if ident in _CALL_WORDS_NAMES:
        return ident
    if isinstance(expr, ast.Constant) and expr.value in _CALL_WORDS_NAMES:
        return repr(expr.value)
    for child in ast.iter_child_nodes(expr):
        hit = _names_the_calls_words(child)
        if hit:
            return hit
    return None


def test_no_log_line_names_what_a_call_said():
    hits = []
    for rel, path in _phone_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in _log_calls(tree):
            for value in _logged_values(call):
                hit = _names_the_calls_words(value)
                if hit:
                    hits.append(f"{rel}:{value.lineno} logs {ast.unparse(value)!r} ({hit})")
    assert not hits, hits


def test_the_words_guard_catches_the_forms_it_names():
    def logged(src):
        call = next(_log_calls(ast.parse(src)))
        return [_names_the_calls_words(v) for v in _logged_values(call)]
    for src in ('logger.info("x %s", outcome)', 'logger.info("x %s", call.summary)',
                'logger.info(f"x {summary}")', 'logger.info("x", extra={"o": record["outcome"]})'):
        assert any(logged(src)), src
    for src in ('logger.info("x %s", self.state.call_outcome)', 'logger.info("x %s", outcome_code)'):
        assert not any(logged(src)), src


def test_the_number_guard_reads_every_module_of_the_service():
    """The guard reads the whole service, not a list of files: a new module
    is read the day it is added."""
    read = {rel for rel, _path in _phone_modules()}
    every = {p.relative_to(_PHONE).as_posix() for p in _PHONE.rglob("*.py")
             if "tests" not in p.relative_to(_PHONE).parts and p.relative_to(_PHONE).parts[0] not in ("venv", ".venv")}
    assert read == every
    assert {"main.py", "calls/call_registry.py", "telephony/transfer.py", "pipeline/pin_gate.py"} <= read


def test_the_number_guard_catches_the_forms_it_names():
    def logged(src):
        call = next(_log_calls(ast.parse(src)))
        return [_names_a_number(v) for v in _logged_values(call)]
    for src in ('logger.info("x %s", phone)', 'logger.debug("x %s", call.did)',
                'logger.warning("x %r", caller_info.get("phone", ""))', 'logger.info(f"x {to_number}")',
                'logger.info("x", extra={"n": number})', 'logger.log(20, "x %s", info["caller_phone"])'):
        assert any(logged(src)), src
    for src in ('logger.info("x %s", loggable_number(phone))', 'logger.info("x %s", phone_route_id)',
                'logger.info("x %s", loggable_label(entry.label))', 'logger.info("x %s", len(number))'):
        hits = [h for h in logged(src) if h]
        assert not hits or src.endswith("len(number))"), (src, hits)


#: The numbers both sides mask, in the shapes calls bring them, with what a
#: log line shows. The platform's test feeds the same numbers through its
#: own labels and holds its mask equal to this one.
_CALLER_NUMBERS = {
    "+30 210 123 4567": "+30••••••••67",
    "+306941234567": "+30••••••••67",
    "+16083191947": "+1••••••••47",
    "+3726123456": "+372•••••56",
    "6941234567": "••••••••67",
    "00306941234567": "••••••••••••67",
}


def test_the_mask_keeps_a_numbers_country_and_its_last_two_digits():
    from telephony.transfer import loggable_number
    for number, logged in _CALLER_NUMBERS.items():
        assert loggable_number(number) == logged, number
        assert re.sub(r"\D", "", number)[3:-2] not in loggable_number(number), number
    for withheld in ("", None, "anonymous", "withheld"):
        assert loggable_number(withheld) == "a withheld number"


def test_a_registered_calls_log_line_names_its_numbers_masked(caplog):
    """The call's registration names the caller and the line it came on by
    their country and last two digits; the cache keeps the numbers whole."""
    import logging

    from calls.call_registry import CallRegistry
    reg = CallRegistry()
    with caplog.at_level(logging.DEBUG, logger="call_registry"):
        reg.register("uuid-mask-1", phone="+306941234567", did="+302101112233", source="test")
    assert "+30••••••••67" in caplog.text
    assert "6941234567" not in caplog.text and "2101112233" not in caplog.text
    assert reg.pop_for_uuid("uuid-mask-1")["phone"] == "+306941234567"

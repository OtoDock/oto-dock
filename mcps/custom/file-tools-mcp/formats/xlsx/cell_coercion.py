"""write_xlsx's cell values: dates and times from text, number-format presets."""

import datetime
import re

from results import OpCtx

# Named number-format presets (case-insensitive lookup). Anything not listed
# passes through verbatim as a raw Excel format code.
_NUMBER_FORMAT_PRESETS = {
    "date": "dd/mm/yyyy",
    "date-iso": "yyyy-mm-dd",
    "datetime": "dd/mm/yyyy hh:mm",
    "time": "hh:mm",
    "percent": "0.00%",
    "number": "#,##0.00",
    "integer": "#,##0",
    "currency": "€#,##0.00",
    "currency:usd": "$#,##0.00",
    "currency:gbp": "£#,##0.00",
    "text": "@",
}


def _resolve_number_format(nf):
    """Preset name → Excel format code; anything else passes through verbatim."""
    if isinstance(nf, str):
        return _NUMBER_FORMAT_PRESETS.get(nf.strip().casefold(), nf)
    return nf


# Strict ISO shapes — full-string matches, then VALIDATED by parsing
# ("2026-13-45" matches the regex but is not a date). re.ASCII: without it \d
# matches e.g. Arabic-Indic digits, which then fail fromisoformat and warn as
# "invalid ISO" for strings that were never meant as dates.
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


_ISO_DATETIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?", re.ASCII
)


_ISO_TIME_RE = re.compile(r"\d{2}:\d{2}(?::\d{2})?", re.ASCII)


# Excel has no timezones — silently dropping the offset would corrupt data.
_ISO_TZ_RE = re.compile(
    r"(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})",
    re.ASCII,
)


# Ambiguous day/month order ('27/03/2026') — NEVER guessed, warned instead.
_AMBIGUOUS_DATE_RE = re.compile(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", re.ASCII)


_TEMPORAL_KINDS = ("date", "datetime", "time")


# Decided display for auto-converted values: European dd/mm/yyyy.
_AUTO_DISPLAY = {"date": "dd/mm/yyyy", "datetime": "dd/mm/yyyy hh:mm"}


def _auto_display_format(kind: str, value) -> str:
    if kind == "time":
        return "hh:mm:ss" if value.second or value.microsecond else "hh:mm"
    return _AUTO_DISPLAY[kind]


def _coerce_cell_value(value, explicit_type=None):
    """(coerced value, kind) — kind ∈ date/datetime/time, a text-warned-*
    marker, or None (untouched).

    ONLY strings are ever examined: numbers, bools and None pass through
    byte-identical (raw Excel serials must keep working), as do formula
    strings and anything under explicit type "text". Explicit types
    date/datetime/time accept the SAME strict ISO — they never unlock
    guessing, they just turn a silent text landing into a warning."""
    if not isinstance(value, str) or explicit_type == "text" or value.startswith("="):
        return value, None
    if _ISO_TZ_RE.fullmatch(value):
        return value, "text-warned-tz"
    try:
        if _ISO_DATETIME_RE.fullmatch(value):
            parsed = datetime.datetime.fromisoformat(value)
            # Excel's 1900 date system starts at 1900-01-01 — earlier dates
            # save as serial <= 0 and silently corrupt ('1899-12-31' came
            # back as time(0, 0)).
            if parsed.year < 1900:
                return value, "text-warned-pre1900"
            return parsed, "datetime"
        if _ISO_DATE_RE.fullmatch(value):
            parsed = datetime.date.fromisoformat(value)
            if parsed.year < 1900:
                return value, "text-warned-pre1900"
            return parsed, "date"
        if _ISO_TIME_RE.fullmatch(value):
            return datetime.time.fromisoformat(value), "time"
    except ValueError:
        return value, "text-warned-invalid"
    if _AMBIGUOUS_DATE_RE.fullmatch(value):
        return value, "text-warned-ambiguous"
    if explicit_type in _TEMPORAL_KINDS:
        return value, "text-warned-invalid"
    return value, None


def _set_coerced(cell, value, kind, fmt=None, raw=None):
    """Assign a coerced value with format discipline: an explicit per-cell
    format always wins; a coerced date/datetime/time on a General cell gets
    the decided display format; a pre-existing explicit format (template
    workbooks) is NEVER overridden — openpyxl stamps its own ISO-ish default
    on datetime assignment, so the prior format is captured and restored.
    Exception: a Text-formatted target ('@' — pre-existing or requested via
    fmt) keeps the RAW string — a date serial displayed through '@' shows as
    a bare number. Returns the effective kind for tallying."""
    prior = cell.number_format
    fmt = _resolve_number_format(fmt) if fmt else None
    if kind in _TEMPORAL_KINDS and (fmt or prior) == "@" and raw is not None:
        cell.value = raw
        if fmt:
            cell.number_format = fmt
        return "text-warned-textfmt"
    cell.value = value
    if fmt:
        cell.number_format = fmt
    elif kind in _TEMPORAL_KINDS:
        cell.number_format = (
            _auto_display_format(kind, value) if prior == "General" else prior
        )
    return kind


# Aggregate coercion reporting — one line per op (a 500-cell write must not
# emit 500 lines): conversions to notes, warned-text kinds to errors with a
# count and ONE example cell ref.
_COERCE_WARN_TEXT = {
    "text-warned-ambiguous": (
        "look like dates but were written as TEXT (e.g. {ex}) — write ISO "
        '2026-03-27, or pass type: "date"'
    ),
    "text-warned-tz": (
        "carry a timezone suffix and were written as TEXT (e.g. {ex}) — "
        "Excel has no timezones; convert and drop the offset"
    ),
    "text-warned-invalid": (
        "are not valid ISO dates/times and were written as TEXT (e.g. {ex}) "
        "— write strict ISO like 2026-03-27, 2026-03-27T14:30 or 14:30"
    ),
    "text-warned-pre1900": (
        "predate Excel's 1900 date system and were written as TEXT (e.g. "
        "{ex}) — Excel cannot store dates before 1900-01-01 as real dates"
    ),
    "text-warned-textfmt": (
        "target Text-formatted cells ('@') and were written as TEXT (e.g. "
        "{ex}) — clear the cell's Text format or pass format: 'date' to "
        "store real dates"
    ),
}


def _tally_coercion(tally: dict, kind: str, value, ref: str) -> None:
    if kind in _TEMPORAL_KINDS:
        tally["converted"] += 1
    else:
        tally["warned"].setdefault(kind, [0, value, ref])[0] += 1


def _flush_coercion(tally: dict, ctx: OpCtx, sheet: str) -> None:
    if tally["converted"]:
        ctx.note(
            f"on '{sheet}': {tally['converted']} ISO date/time value(s) "
            f"written as real dates (dd/mm/yyyy)"
        )
    for kind, (n, val, ref) in sorted(tally["warned"].items()):
        ctx.warn(f"{n} value(s) " + _COERCE_WARN_TEXT[kind].format(ex=f"'{val}' at {ref}"))

"""Every pattern a person writes into a check runs through RE2
(``google-re2``): a condition's ``commands``, its ``globs`` (compiled to a
pattern) and a schema section's ``pattern`` / ``patternProperties``. RE2
matches in linear time, so no pattern can stall the event loop the
conditions and the schema kind run on; it has no backreferences and no
lookaround, which a check refuses at save with RE2's own words.

A schema section refers only to its own document: a reference outside it
is refused at save, and the validator resolves no other document.
"""

from __future__ import annotations

import functools
import logging

import re2

logger = logging.getLogger("checks")

# A pattern (a glob) longer than this is refused at save (RE2 is linear in
# the text AND the pattern; a condition runs on every turn).
MAX_PATTERN_CHARS = 512
MAX_GLOB_CHARS = 256

_OPTIONS = re2.Options()
_OPTIONS.log_errors = False


class PatternError(ValueError):
    """A pattern RE2 does not take; the message says why."""


class OutsideReference(PatternError):
    """A schema that refers to a document other than its own."""


def _why(e: Exception) -> str:
    arg = e.args[0] if e.args else ""
    text = arg.decode("utf-8", "replace") if isinstance(arg, bytes) else str(arg)
    return text or "not a pattern RE2 accepts"


@functools.lru_cache(maxsize=512)
def compile(pattern: str):
    try:
        return re2.compile(pattern, options=_OPTIONS)
    except re2.error as e:
        raise PatternError(_why(e)) from None


def check(pattern: str) -> None:
    """``PatternError`` for a pattern a check may not carry."""
    if not isinstance(pattern, str):
        raise PatternError("a pattern is text")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise PatternError(f"longer than {MAX_PATTERN_CHARS} characters")
    compile(pattern)


def check_glob(glob: str) -> None:
    """``PatternError`` for a glob a check may not carry (its RE2 form is
    what runs)."""
    from services.checks import classify
    if len(glob) > MAX_GLOB_CHARS:
        raise PatternError(f"longer than {MAX_GLOB_CHARS} characters")
    compile(classify.glob_pattern(glob))


def search(pattern: str, text: str) -> bool:
    """RE2 ``search``; a pattern RE2 refuses matches nothing (a saved
    document never carries one: the validator refused it)."""
    try:
        return compile(pattern).search(text) is not None
    except PatternError:
        logger.warning("checks: a pattern RE2 refuses reached a match: %r", pattern[:80])
        return False


# ── a schema section's patterns ────────────────────────────────────────────

# Keywords whose value is data, never a subschema: a "pattern" key inside
# them is an instance's field, not a pattern.
_DATA_KEYWORDS = frozenset({"const", "enum", "default", "examples"})
# Keywords whose value maps names to subschemas: its keys are names (a
# property may be called "default"), only its values are schemas.
_SCHEMA_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
# The keywords whose value names another schema by its address; one that
# does not start with "#" names a document other than the check's.
_REFERENCES = frozenset({"$ref", "$dynamicRef", "$recursiveRef"})


def _schemas(node):
    """Each schema object inside a JSON schema, the root first. A keyword
    whose value is data is not entered; a map of names to schemas is read
    by its values alone."""
    if isinstance(node, list):
        for x in node:
            yield from _schemas(x)
        return
    if not isinstance(node, dict):
        return
    yield node
    for key, value in node.items():
        if key in _DATA_KEYWORDS:
            continue
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            yield from _schemas(list(value.values()))
        else:
            yield from _schemas(value)


def schema_patterns(schema) -> list[str]:
    """Every ``pattern`` and ``patternProperties`` key in a JSON schema."""
    out: list[str] = []
    for node in _schemas(schema):
        if isinstance(node.get("pattern"), str):
            out.append(node["pattern"])
        if isinstance(node.get("patternProperties"), dict):
            out.extend(k for k in node["patternProperties"] if isinstance(k, str))
    return out


def _uses(schema, keyword: str) -> bool:
    return any(keyword in node for node in _schemas(schema))


def schema_references(schema) -> list[str]:
    """Every reference a JSON schema makes, as written."""
    return [node[k] for node in _schemas(schema) for k in sorted(_REFERENCES) if isinstance(node.get(k), str)]


def check_schema(schema: dict) -> None:
    """``OutsideReference`` for a schema that refers outside its own
    document; ``PatternError`` for one whose patterns RE2 refuses, or one
    that pairs ``unevaluatedProperties`` with ``patternProperties`` (the
    library evaluates that pair with Python's own engine)."""
    for ref in schema_references(schema):
        if not ref.startswith("#"):
            raise OutsideReference(f"A check's schema may only point inside its own file. "
                                   f"{ref[:80]!r} points outside it.")
    for p in schema_patterns(schema):
        try:
            check(p)
        except PatternError as e:
            raise PatternError(f"the pattern {p[:80]!r}: {e}") from None
    if _uses(schema, "unevaluatedProperties") and _uses(schema, "patternProperties"):
        raise PatternError("unevaluatedProperties cannot stand with patternProperties in "
                           "a check's schema. Use additionalProperties")


@functools.lru_cache(maxsize=1)
def validator_class():
    """Draft 2020-12 with ``pattern``, ``patternProperties`` and
    ``additionalProperties`` matched by RE2 (the library's own use Python's
    backtracking engine), resolving references inside the schema alone: a
    registry with nothing in it retrieves nothing, where the library's
    default would fetch an address it does not hold."""
    import jsonschema
    import referencing
    from jsonschema import ValidationError, validators

    def pattern(validator, patrn, instance, schema):
        if validator.is_type(instance, "string") and not search(patrn, instance):
            yield ValidationError(f"{instance!r} does not match {patrn!r}")

    def pattern_properties(validator, pattern_props, instance, schema):
        if not validator.is_type(instance, "object"):
            return
        for patrn, subschema in pattern_props.items():
            for k, v in instance.items():
                if search(patrn, k):
                    yield from validator.descend(v, subschema, path=k, schema_path=patrn)

    def additional_properties(validator, ap, instance, schema):
        if not validator.is_type(instance, "object"):
            return
        props = schema.get("properties", {})
        pats = list(schema.get("patternProperties", {}))
        extras = [k for k in instance
                  if k not in props and not any(search(p, k) for p in pats)]
        if validator.is_type(ap, "object"):
            for extra in extras:
                yield from validator.descend(instance[extra], ap, path=extra)
        elif not ap and extras:
            names = ", ".join(repr(e) for e in sorted(extras, key=str))
            if pats:
                yield ValidationError(f"{names} {'does' if len(extras) == 1 else 'do'} not match "
                                      f"any of the regexes: {', '.join(repr(p) for p in sorted(pats))}")
            else:
                yield ValidationError(f"Additional properties are not allowed ({names} "
                                      f"{'was' if len(extras) == 1 else 'were'} unexpected)")

    extended = validators.extend(jsonschema.Draft202012Validator, {
        "pattern": pattern,
        "patternProperties": pattern_properties,
        "additionalProperties": additional_properties,
    })
    return functools.partial(extended, registry=referencing.Registry())

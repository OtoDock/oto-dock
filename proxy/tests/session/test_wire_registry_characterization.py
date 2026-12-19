"""Characterization of the wire catalogue, ``ws.wire_events``: every public name it binds,
with its value. A frame name and a reason code by their string, a table (``FRAMES``,
``INBOUND``, ``WIRE_OF_EVENT`` and the rest) with its entries in their order, a payload
``TypedDict`` with its fields in their order and which of them are required, a
``NamedTuple`` with its fields, a function by its signature. A module split moves a
definition to another module and keeps its name bound here, so the golden stays the same;
a frame that lost a field, a table entry that moved, or a name that is no longer bound
here shows."""

from __future__ import annotations

import inspect
import typing

from tests.fixtures.characterization.golden_master import check_golden

_FOREIGN = ("typing", "typing_extensions", "__future__", "builtins", "collections.abc")


def _value(v):
    """A JSON form that keeps every order the wire depends on."""
    if isinstance(v, dict):
        return {"dict": [[_value(k), _value(x)] for k, x in v.items()]}
    if isinstance(v, tuple) and hasattr(v, "_fields"):
        return {type(v).__name__: [[f, _value(getattr(v, f))] for f in v._fields]}
    if isinstance(v, (list, tuple)):
        return [_value(x) for x in v]
    if isinstance(v, (set, frozenset)):
        return {"set": sorted(_value(x) for x in v)}
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return repr(v)


def _ann(t) -> str:
    """An annotation's text: a forward reference names its module, which a move changes."""
    return t.__forward_arg__ if isinstance(t, typing.ForwardRef) else str(t)


def _entry(v):
    if isinstance(v, type) and typing.is_typeddict(v):
        hints = v.__annotations__
        return {"typeddict": [[k, _ann(t)] for k, t in hints.items()],
                "required": sorted(v.__required_keys__), "total": v.__total__,
                "bases": [b.__name__ for b in v.__orig_bases__] if hasattr(v, "__orig_bases__") else []}
    if isinstance(v, type) and issubclass(v, tuple) and hasattr(v, "_fields"):
        return {"namedtuple": list(v._fields), "defaults": _value(dict(v._field_defaults)),
                "annotations": [[k, _ann(t)] for k, t in v.__annotations__.items()]}
    if isinstance(v, type):
        return {"class": sorted(k for k in vars(v) if not k.startswith("__"))}
    if inspect.isfunction(v):
        return {"function": str(inspect.signature(v))}
    return {"value": _value(v)}


def test_the_wire_catalogue():
    from ws import wire_events

    table = {}
    for name, v in vars(wire_events).items():
        if name.startswith("_") or inspect.ismodule(v):
            continue
        if getattr(v, "__module__", None) in _FOREIGN or isinstance(v, typing._SpecialForm):
            continue
        table[name] = _entry(v)
    check_golden("wire-registry/catalogue", table)

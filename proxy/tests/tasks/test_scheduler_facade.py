"""The scheduler's facade (``services/scheduler/scheduler.py``) re-exports its
pieces' functions, models and registries, never a constant: a constant is
read from the piece that defines it, since a copy bound on the facade would
not follow a change of the piece's own."""

from __future__ import annotations

import ast
import importlib

from tests._paths import PROXY_DIR

_SCALARS = (bool, int, float, str, bytes)


def _re_exports() -> list[tuple[str, str]]:
    source = (PROXY_DIR / "services/scheduler/scheduler.py").read_text(encoding="utf-8")
    found = []
    for node in ast.parse(source).body:
        if (isinstance(node, ast.ImportFrom) and node.module
                and node.module.startswith("services.scheduler.")):
            found.extend((node.module, alias.name) for alias in node.names)
    return found


def test_the_facade_re_exports_no_constant_of_its_pieces():
    names = _re_exports()
    assert names, "the facade re-exports from its pieces"
    constants = [f"{module}.{name}" for module, name in names
                 if isinstance(getattr(importlib.import_module(module), name), _SCALARS)]
    assert constants == []

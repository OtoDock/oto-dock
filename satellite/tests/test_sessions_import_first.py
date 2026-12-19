"""Every module the session manager is built from can be the first one a process imports.

``SessionManager`` takes its methods from a chain of mixins, each in a module of its own; a
piece imports only the pieces below it and never ``session_manager``. A piece that needed its
facade loaded first would fail here, in a fresh interpreter, rather than on a computer that
imports it in another order.

The manager's module keeps the names it had before its split by re-export. Each is the piece's
own object, a method is defined once along the chain, and a test that patches a name patches
every module of the split that reads it.
"""

from __future__ import annotations

import ast
import importlib
import subprocess
import symtable
import sys
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PIECES = ("host_paths", "mcp_sync", "file_channel", "terminals", "session_resume", "session_manager")
# The names the manager's module had before the split and modules of the program or tests take from it.
OLD_PATH = {"MCP_CATEGORIES", "_check_satellite_host_policy", "_claude_runtime_root", "_manifest_pages",
            "_source_build_of", "_under_engine_home", "_validate_satellite_host_path"}


@pytest.mark.parametrize("piece", PIECES)
def test_a_piece_imports_first(piece: str) -> None:
    out = subprocess.run([sys.executable, "-c", f"import satellite.sessions.{piece}"], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr[-2000:]


def test_no_piece_imports_the_manager() -> None:
    for piece in PIECES[:-1]:
        text = (ROOT / "satellite" / "sessions" / f"{piece}.py").read_text(encoding="utf-8")
        assert "session_manager" not in "".join(
            line for line in text.splitlines() if line.lstrip().startswith(("from ", "import "))), piece


def _source(piece: str) -> str:
    return (ROOT / "satellite" / "sessions" / f"{piece}.py").read_text(encoding="utf-8")


def _defined(piece: str) -> set[str]:
    out: set[str] = set()
    for node in ast.parse(_source(piece)).body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        out |= {x.id for t in targets if t is not None for x in ast.walk(t) if isinstance(x, ast.Name)}
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
    return out


def test_the_old_path_is_each_piece_s_own_object() -> None:
    facade = vars(importlib.import_module("satellite.sessions.session_manager"))
    assert sorted(OLD_PATH - facade.keys()) == []
    copies = [f"{piece}.{name}" for piece in PIECES[:-1] for name in sorted(_defined(piece) & facade.keys())
              if facade[name] is not getattr(importlib.import_module(f"satellite.sessions.{piece}"), name)]
    assert copies == [], "the manager's module binds a copy"


def test_a_method_is_defined_once_along_the_chain() -> None:
    from satellite.sessions.session_manager import SessionManager
    chain = [c for c in SessionManager.__mro__ if c.__module__.startswith("satellite.sessions.")]
    assert len(chain) > len(PIECES) - 3, chain
    names = [n for c in chain for n in vars(c) if not (n.startswith("__") and n.endswith("__"))]
    assert sorted({n for n in names if names.count(n) > 1}) == []


def _read(piece: str) -> set[str]:
    """The names a module's own statements read from its top, at any depth."""
    out: set[str] = set()
    tables = [symtable.symtable(_source(piece), piece, "exec")]
    while tables:
        table = tables.pop()
        tables += table.get_children()
        out |= {s.get_name() for s in table.get_symbols()
                if s.is_referenced() and (table.get_type() == "module" or s.is_global())}
    return out


def _imported(piece: str) -> set[str]:
    return {a.asname or a.name.split(".")[0] for node in ast.parse(_source(piece)).body
            if isinstance(node, (ast.Import, ast.ImportFrom)) for a in node.names}


def test_a_patch_reaches_every_reader_of_the_split() -> None:
    readers = defaultdict(set)
    for piece in PIECES:
        for name in _read(piece) & (_defined(piece) | _imported(piece)):
            readers[name].add(piece)
    missed = []
    for path in sorted((ROOT / "satellite" / "tests").rglob("*.py")):
        patched = defaultdict(set)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        heads = {a.asname or a.name: a.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                 and node.module == "satellite.sessions" for a in node.names if a.name in PIECES}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            first, second = node.args[0], (node.args[1] if len(node.args) > 1 else None)
            if (isinstance(first, ast.Name) and first.id in heads and isinstance(second, ast.Constant)
                    and isinstance(second.value, str)):
                patched[second.value].add(heads[first.id])
            elif isinstance(first, ast.Constant) and str(first.value).startswith("satellite.sessions."):
                piece, _, name = first.value.removeprefix("satellite.sessions.").partition(".")
                if piece in PIECES:
                    patched[name.split(".")[0]].add(piece)
        missed += [f"{path.name}: {name} is read by {sorted(readers[name] - on)} too" for name, on in patched.items()
                   if readers[name] - on]
    assert missed == []

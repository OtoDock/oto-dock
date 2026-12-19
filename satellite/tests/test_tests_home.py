"""The program's tests run under a home folder of their own (``conftest.py``,
``_home_is_a_temp_folder``): a box that runs the suite may have a live program
under the real one."""

import ast
import os
import pwd
import sys
from pathlib import Path

import pytest

from satellite import config

from . import conftest

_SATELLITE = Path(__file__).resolve().parents[1]
_HOME_READS = {"home", "otodock_dir", "expanduser"}


def test_no_program_test_reaches_the_real_home(monkeypatch):
    """A module that holds ``otodock_dir`` by name meets the check too: it
    sits at ``Path.home``, which every such read passes."""
    from satellite.transport import lifecycle_update
    monkeypatch.setenv("HOME", pwd.getpwuid(os.getuid()).pw_dir)
    for read in (lifecycle_update.otodock_dir, config.otodock_dir, Path.home,
                 lambda: os.path.expanduser("~/.local/bin/uv"), lambda: Path("~/x").expanduser()):
        with pytest.raises(RuntimeError, match="outside its temp folder"):
            read()
    assert os.path.expanduser("/opt/x") == "/opt/x"
    # The refusals are recorded for the teardown; this test made them on purpose.
    conftest._OUTSIDE.clear()


def test_the_tests_home_is_a_temp_folder(tmp_path_factory):
    root = tmp_path_factory.getbasetemp().resolve()
    assert Path.home().resolve().is_relative_to(root)
    assert config.otodock_dir().resolve().is_relative_to(root)
    for module, attribute, _parts in conftest.IMPORT_TIME_HOME:
        assert Path(getattr(sys.modules[module], attribute)).resolve().is_relative_to(root), attribute


def _import_time_home_reads() -> set[tuple[str, str]]:
    """Every value a module of the program computes from the home folder when
    it loads: a module-level assignment, or a function's default."""
    found = set()
    for path in sorted(_SATELLITE.rglob("*.py")):
        rel = path.relative_to(_SATELLITE.parent)
        if "tests" in rel.parts or "venv" in rel.parts:
            continue
        module = ".".join(rel.with_suffix("").parts)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        loaded: list[tuple[str, ast.AST]] = []
        for node in tree.body:
            if isinstance(node, ast.Assign):
                loaded += [(ast.unparse(t), node.value) for t in node.targets]
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                loaded.append((ast.unparse(node.target), node.value))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                loaded += [(f"{node.name}()", d) for d in node.args.defaults + node.args.kw_defaults if d]
        for name, value in loaded:
            for sub in ast.walk(value):
                func = getattr(sub, "func", None)
                called = getattr(func, "attr", None) or getattr(func, "id", None)
                if isinstance(sub, ast.Call) and called in _HOME_READS:
                    found.add((module, name))
                    break
    return found


def test_every_value_read_from_the_home_at_import_is_pointed_at_the_tests_home():
    listed = {(module, attribute) for module, attribute, _parts in conftest.IMPORT_TIME_HOME}
    assert _import_time_home_reads() == listed

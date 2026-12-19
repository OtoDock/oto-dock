"""The agents tree has two names, ``config.AGENTS_DIR`` and the path policy's
``_AGENTS_DIR`` (read once at import). The suite's ``monkeypatch`` moves both
together, so a test's paths are judged by the role matrix wherever its folder is,
never by the sandbox's /tmp rule; and no test moves the first by another way.

Run: cd proxy && venv/bin/pytest tests/core/test_agents_dir_pin.py -v
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import config
from auth import path_policy
from tests._paths import REPO_ROOT, tracked_files


def test_moving_the_agents_tree_moves_the_policys_too(monkeypatch, tmp_path):
    before = path_policy._AGENTS_DIR
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
    assert path_policy._AGENTS_DIR == (tmp_path / "agents").resolve()
    monkeypatch.undo()
    assert path_policy._AGENTS_DIR == before and config.AGENTS_DIR != tmp_path / "agents"


def test_the_dotted_form_and_a_context_move_both(monkeypatch, tmp_path):
    before = (config.AGENTS_DIR, path_policy._AGENTS_DIR)
    with monkeypatch.context() as inner:
        inner.setattr("config.AGENTS_DIR", tmp_path)
        assert path_policy._AGENTS_DIR == tmp_path.resolve()
    assert (config.AGENTS_DIR, path_policy._AGENTS_DIR) == before


def test_a_policy_root_set_after_the_tree_is_kept(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "a")
    monkeypatch.setattr(path_policy, "_AGENTS_DIR", (tmp_path / "b").resolve())
    assert path_policy._AGENTS_DIR == (tmp_path / "b").resolve()


def test_another_patch_leaves_the_policy_alone(monkeypatch, tmp_path):
    before = path_policy._AGENTS_DIR
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path)
    assert path_policy._AGENTS_DIR == before


# The suite's own conftest sets the tree once, at import, before any test.
ROOT_CONFTEST = "proxy/tests/conftest.py"


def _names_the_tree(node: ast.Call) -> bool:
    return any(isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.endswith("AGENTS_DIR")
               and not a.value.endswith("_AGENTS_DIR") for a in node.args)


def _makes_a_bare_monkeypatch(node: ast.Call) -> bool:
    """``pytest.MonkeyPatch()`` or ``pytest.MonkeyPatch.context()``: pytest's own class, not the suite's."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "context":
        func = func.value
    return (isinstance(func, ast.Attribute) and func.attr == "MonkeyPatch") or getattr(func, "id", "") == "MonkeyPatch"


def _own_calls(scope: ast.AST) -> list[ast.Call]:
    """The calls of a function or a module, not those of the functions inside it."""
    calls, todo = [], list(ast.iter_child_nodes(scope))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            calls.append(node)
        todo.extend(ast.iter_child_nodes(node))
    return calls


def _bypasses(path, tree: ast.Module) -> list[str]:
    """The ways a test could move the agents tree past the suite's monkeypatch."""
    found = []
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))] + [tree]
    for scope in scopes:
        calls = _own_calls(scope)
        moves = [c for c in calls if isinstance(c.func, ast.Attribute) and c.func.attr == "setattr" and _names_the_tree(c)]
        if moves and any(_makes_a_bare_monkeypatch(c) for c in calls):
            found.append(f"{path}:{moves[0].lineno}: pytest's own MonkeyPatch moves AGENTS_DIR")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in ("patch", "object") and _names_the_tree(node):
                found.append(f"{path}:{node.lineno}: mock.{name} of AGENTS_DIR")
            elif isinstance(func, ast.Name) and func.id == "setattr" and _names_the_tree(node):
                found.append(f"{path}:{node.lineno}: the builtin setattr of AGENTS_DIR")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "AGENTS_DIR" and str(path) != ROOT_CONFTEST:
                    found.append(f"{path}:{node.lineno}: an assignment to AGENTS_DIR")
    return sorted(set(found))


@pytest.mark.parametrize(("source", "said"), [
    ('with pytest.MonkeyPatch.context() as mp:\n    mp.setattr(config, "AGENTS_DIR", x)\n', "pytest's own MonkeyPatch"),
    ('def test_x():\n    mp = pytest.MonkeyPatch()\n    mp.setattr("config.AGENTS_DIR", x)\n', "pytest's own MonkeyPatch"),
    ('def test_x():\n    setattr(config, "AGENTS_DIR", x)\n', "the builtin setattr"),
    ('def test_x():\n    config.AGENTS_DIR = x\n', "an assignment"),
    ('with patch("config.AGENTS_DIR", x):\n    pass\n', "mock.patch"),
])
def test_the_guard_finds_each_way_past_the_suites_monkeypatch(source, said):
    found = _bypasses(Path("proxy/tests/x/test_y.py"), ast.parse(source))
    assert len(found) == 1 and said in found[0], found


def test_the_guard_leaves_the_suites_own_ways_alone():
    source = ('def test_x(monkeypatch):\n    monkeypatch.setattr(config, "AGENTS_DIR", x)\n'
              '    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", y)\n'
              '    with monkeypatch.context() as inner:\n        inner.setattr("config.AGENTS_DIR", z)\n')
    assert _bypasses(Path("proxy/tests/x/test_y.py"), ast.parse(source)) == []
    # The root conftest's own assignment, and no other conftest's.
    assign = ast.parse("config.AGENTS_DIR = root\n")
    assert _bypasses(Path(ROOT_CONFTEST), assign) == []
    assert _bypasses(Path("proxy/tests/remote/conftest.py"), assign) != []


def test_no_test_moves_the_agents_tree_past_the_suites_monkeypatch():
    found = []
    for path in tracked_files(("proxy/tests",), (".py",)):
        text = path.read_text(encoding="utf-8")
        if "AGENTS_DIR" in text:
            found += _bypasses(path.relative_to(REPO_ROOT), ast.parse(text))
    assert not found, found

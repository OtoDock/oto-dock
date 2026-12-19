"""What the manifest of a tool that ships with OtoDock holds about its
functions' labels (``mcp_permissions``): no function whose own label says it
changes something is left to a manifest default tier looser than that
label gives; a rule looser than a function's label names that function
exactly; and a function an earlier release labelled "only reads" that no
longer is has a rule above ``open`` (``shipped_read_only_functions.json``
keeps the names each tool labels read-only).

The labels are read from each tool's code, not from a running program:

- Python, by its syntax tree. A label is a ``ToolAnnotations(...)`` call or a
  dict literal with a hint key, never with a part handed in by ``**``; it
  belongs to the function a ``Tool(...)`` call, a ``@<server>.tool(...)``
  decorator (its ``name=`` or first argument, else the function's name), a
  dict with a ``"name"`` key or a schema table keyed by the function's name
  gives it, directly or through a module constant. A name labelled in two
  files of a tool is labelled the same in both.
- JavaScript, by its text: each ``annotations: { ... }`` object, whose
  values are ``true`` or ``false``, belongs to the ``name: "..."`` written
  before it in the same tool object.

Every label written in a tool's code must be read and tied to a function's
name, and every tool must give at least one: a tool whose labels this reader
cannot read fails, it never passes on an empty list.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

import config
from services.mcp import mcp_permissions
from services.mcp.mcp_manifest_parse import _parse_manifest

_STRICTNESS = {"open": 0, "standard": 1, "sensitive": 2, "critical": 3}
_SKIP_PARTS = {"tests", "test", "node_modules", "venv", ".venv", "__pycache__", "dist"}
_JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts"}
#: The functions each shipped tool labels read-only, by tool folder.
READ_ONLY_FILE = Path(__file__).with_name("shipped_read_only_functions.json")


def _shipped_dirs() -> list[Path]:
    return sorted(p.parent for p in (Path(config.MCPS_DIR) / "custom").glob("*/manifest.json"))


def _sources(tool_dir: Path, suffixes: set[str]) -> list[Path]:
    return sorted(p for p in tool_dir.rglob("*") if p.suffix in suffixes and p.is_file()
                  and not _SKIP_PARTS & set(p.relative_to(tool_dir).parts))


# --- Python -------------------------------------------------------------------


def _is_hint_dict(node: ast.AST) -> bool:
    return isinstance(node, ast.Dict) and any(
        isinstance(k, ast.Constant) and k.value in mcp_permissions.HINT_KEYS for k in node.keys)


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return getattr(node.func, "id", "") or getattr(node.func, "attr", "")
    return ""


def _is_passed_on(node: ast.AST) -> bool:
    """``ToolAnnotations(**x)``: a label written elsewhere, handed on."""
    return (_call_name(node) == "ToolAnnotations" and isinstance(node, ast.Call) and not node.args
            and bool(node.keywords) and all(k.arg is None for k in node.keywords))


def _is_hint(node: ast.AST) -> bool:
    return (_call_name(node) == "ToolAnnotations" and not _is_passed_on(node)) or _is_hint_dict(node)


def _literal_hints(node: ast.AST, where: str) -> dict:
    """The hints a ``ToolAnnotations(...)`` call or a dict literal writes."""
    pairs: list[tuple[object, ast.AST]]
    if isinstance(node, ast.Dict):
        assert None not in node.keys, f"{where}: a label with a part handed in by **"
        pairs = [(k.value if isinstance(k, ast.Constant) else None, v) for k, v in zip(node.keys, node.values, strict=True)]
    else:
        assert isinstance(node, ast.Call) and not node.args, f"{where}: a label with positional values"
        assert all(kw.arg for kw in node.keywords), f"{where}: a label with a part handed in by **"
        pairs = [(kw.arg, kw.value) for kw in node.keywords]
    out = {}
    for key, value in pairs:
        if key in mcp_permissions.HINT_KEYS:
            assert isinstance(value, ast.Constant) and isinstance(value.value, bool), \
                f"{where}: the label's {key} is not written as True or False"
            out[key] = value.value
    return out


class _PyFile:
    """One Python file: its labels, each tied to a function's name."""

    def __init__(self, path: Path):
        self.path = path
        self.tree = ast.parse(path.read_text(encoding="utf-8"))
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(self.tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        self.strings: dict[str, str] = {}
        self.constants: dict[str, ast.AST] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    self.strings[name] = node.value.value
                elif _is_hint(node.value):
                    self.constants[name] = node.value
        self.labels: dict[str, dict] = {}
        self.read: set[ast.AST] = set()

    def where(self, node: ast.AST) -> str:
        return f"{self.path}:{getattr(node, 'lineno', '?')}"

    def _string(self, node: ast.AST | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return self.strings.get(node.id)
        return None

    def _tie(self, name: str | None, value: ast.AST, at: ast.AST) -> None:
        """A function's label: a literal, or a constant holding one. A label
        handed on from elsewhere (a table's entry, ``ToolAnnotations(**x)``)
        is read where it is written: ``unread`` holds every literal to it."""
        if isinstance(value, ast.Name) and value.id in self.constants:
            value = self.constants[value.id]
        if not _is_hint(value):
            return
        assert name, f"{self.where(at)}: a label whose function's name is not written as text"
        hints = _literal_hints(value, self.where(value))
        assert name not in self.labels or self.labels[name] == hints, \
            f"{self.where(at)}: {name} is labelled twice, differently"
        self.labels[name] = hints
        self.read.add(value)

    def read_labels(self) -> None:
        for node in ast.walk(self.tree):
            if _call_name(node) == "Tool":
                kw = {k.arg: k.value for k in node.keywords if k.arg}
                if "annotations" in kw:
                    self._tie(self._string(kw.get("name")), kw["annotations"], node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if _call_name(dec) == "tool":
                        kw = {k.arg: k.value for k in dec.keywords if k.arg}
                        given = self._string(dec.args[0]) if isinstance(dec, ast.Call) and dec.args else None
                        if "annotations" in kw:
                            self._tie(self._string(kw.get("name")) or given or node.name, kw["annotations"], dec)
            if isinstance(node, ast.Dict) and not _is_hint_dict(node):
                keys = [self._string(k) if k is not None else None for k in node.keys]
                if "annotations" in keys:
                    value = node.values[keys.index("annotations")]
                    name = self._string(node.values[keys.index("name")]) if "name" in keys else self._table_key(node)
                    self._tie(name, value, node)

    def _table_key(self, node: ast.Dict) -> str | None:
        """The key a schema table files this tool's dict under."""
        parent = self.parents.get(node)
        if isinstance(parent, ast.Dict) and node in parent.values:
            return self._string(parent.keys[parent.values.index(node)])
        return None

    def unread(self) -> list[str]:
        """Every label written in the file that no function took."""
        return [self.where(n) for n in ast.walk(self.tree)
                if _is_hint(n) and n not in self.read
                and not (_call_name(n) == "ToolAnnotations" and not n.keywords)]


# --- JavaScript ---------------------------------------------------------------

_JS_HINTS = re.compile(r"\b(?:" + "|".join(mcp_permissions.HINT_KEYS) + r")\b")
_JS_ANNOTATIONS = re.compile(r"\bannotations\s*:\s*\{([^{}]*)\}")
_JS_NAME = re.compile(r"\bname\s*:\s*[\"']([A-Za-z0-9_\-]+)[\"']")
_JS_PAIR = re.compile(r"^\s*(\w+)\s*:\s*(true|false)\s*$")


def _js_labels(path: Path) -> dict[str, dict]:
    text = path.read_text(encoding="utf-8")
    labels: dict[str, dict] = {}
    covered: list[tuple[int, int]] = []
    last_end = 0
    for match in _JS_ANNOTATIONS.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        names = _JS_NAME.findall(text, last_end, match.start())
        assert len(names) == 1, f"{path}:{line}: a label with {len(names)} function names written before it"
        hints = {}
        for part in filter(str.strip, match.group(1).split(",")):
            pair = _JS_PAIR.match(part)
            assert pair and pair.group(1) in mcp_permissions.HINT_KEYS, f"{path}:{line}: the label part {part!r}"
            hints[pair.group(1)] = pair.group(2) == "true"
        labels[names[0]] = hints
        covered.append(match.span())
        last_end = match.end()
    for hint in _JS_HINTS.finditer(text):
        assert any(a <= hint.start() < b for a, b in covered), \
            f"{path}:{text.count(chr(10), 0, hint.start()) + 1}: a label this reader cannot read"
    return labels


# --- The tools ----------------------------------------------------------------


def _merge(labels: dict[str, dict], found: dict[str, dict], path: Path) -> None:
    for name, hints in found.items():
        assert labels.get(name, hints) == hints, f"{path}: {name} is labelled differently in another file"
        labels[name] = hints


def shipped_labels(tool_dir: Path) -> dict[str, dict]:
    """The labels a shipped tool's code writes, by function name."""
    labels: dict[str, dict] = {}
    for path in _sources(tool_dir, {".py"}):
        source = _PyFile(path)
        source.read_labels()
        assert not source.unread(), f"labels no function took: {source.unread()}"
        _merge(labels, source.labels, path)
    for path in _sources(tool_dir, _JS_SUFFIXES):
        _merge(labels, _js_labels(path), path)
    assert labels, f"{tool_dir.name}: no label read from its code"
    return labels


@pytest.mark.parametrize("tool_dir", _shipped_dirs(), ids=lambda d: d.name)
def test_a_shipped_tools_manifest_names_every_function_that_changes_something(tool_dir):
    manifest = _parse_manifest(tool_dir / "manifest.json")
    assert manifest is not None
    block = manifest.permissions
    default = block.default_tier if block is not None else mcp_permissions.DEFAULT_TIER
    looser = []
    for name, hints in sorted(shipped_labels(tool_dir).items()):
        label_tier = mcp_permissions.hint_tier(hints)
        if label_tier in (None, "open"):
            continue
        if block is not None and mcp_permissions._rule_for(block, name) is not None:
            continue
        if _STRICTNESS[default] < _STRICTNESS[label_tier]:
            looser.append(f"{name} (labelled {label_tier}, default {default})")
    assert not looser, (f"{manifest.name}: name these functions in a permissions rule at their label's tier: "
                        + ", ".join(looser))


@pytest.mark.parametrize("tool_dir", _shipped_dirs(), ids=lambda d: d.name)
def test_a_rule_looser_than_a_label_names_its_function_exactly(tool_dir):
    """Somebody decided it for that function: a glob written for other
    functions never decides one whose label is stricter."""
    manifest = _parse_manifest(tool_dir / "manifest.json")
    assert manifest is not None
    block = manifest.permissions
    by_glob = []
    for name, hints in sorted(shipped_labels(tool_dir).items()):
        rule = mcp_permissions._rule_for(block, name) if block is not None else None
        label_tier = mcp_permissions.hint_tier(hints)
        if rule is None or label_tier is None or rule.tool == name:
            continue
        if _STRICTNESS[rule.tier] < _STRICTNESS[label_tier]:
            by_glob.append(f"{name} (labelled {label_tier}, {rule.tool} gives {rule.tier})")
    assert not by_glob, f"{manifest.name}: give these functions a rule of their own: " + ", ".join(by_glob)


@pytest.mark.parametrize("tool_dir", _shipped_dirs(), ids=lambda d: d.name)
def test_a_function_labelled_read_only_keeps_a_rule_when_it_changes(tool_dir):
    """A label stored by an earlier release counts until a read replaces it:
    a function the file names that no longer only reads needs a rule above
    ``open`` before it ships, and each function labelled read-only is named
    in the file."""
    manifest = _parse_manifest(tool_dir / "manifest.json")
    assert manifest is not None
    block = manifest.permissions
    labels = shipped_labels(tool_dir)
    named = set(json.loads(READ_ONLY_FILE.read_text())[tool_dir.name])
    unnamed = sorted(n for n, h in labels.items() if mcp_permissions.reads_only(h) and n not in named)
    assert not unnamed, f"{tool_dir.name}: add to {READ_ONLY_FILE.name}: " + ", ".join(unnamed)
    unheld = []
    for name in sorted(named & set(labels)):
        if mcp_permissions.reads_only(labels[name]):
            continue
        rule = mcp_permissions._rule_for(block, name) if block is not None else None
        if rule is None or rule.tier == "open":
            unheld.append(name)
    assert not unheld, (f"{tool_dir.name}: these functions no longer only read; give each a rule above open: "
                        + ", ".join(unheld))


def test_there_are_shipped_tools_to_read():
    assert len(_shipped_dirs()) >= 20


_READ = "Tool(name='read', annotations=ToolAnnotations(readOnlyHint=True))\n"


@pytest.mark.parametrize("files", [
    {"server.py": _READ + "Tool(name='go', annotations=ToolAnnotations(readOnlyHint=flag))\n"},
    {"server.py": _READ + "TABLE = [{'annotations': {'readOnlyHint': True}}]\n"},
    {"server.py": _READ + "_RO = ToolAnnotations(readOnlyHint=True)\n"
                          "Tool(name='go', annotations=ToolAnnotations(**_RO.model_dump()))\n"},
    {"server.py": _READ + "register('go', {'readOnlyHint': True})\n"},
    {"server.py": "def go():\n    return 1\n"},
    {"server.py": _READ, "index.js": "const tools = [{ name: 'go', annotations: { readOnlyHint: maybe } }];\n"},
    {"server.py": _READ, "index.js": "const hints = { readOnlyHint: true };\n"},
    {"server.py": _READ, "other.py": "Tool(name='read', annotations=ToolAnnotations(readOnlyHint=False))\n"},
    {"server.py": _READ + "Tool(name='go', annotations={**extra, 'readOnlyHint': True})\n"},
    {"server.py": _READ + "Tool(name='go', annotations=ToolAnnotations(readOnlyHint=True, **extra))\n"},
], ids=["a value that is not True or False", "a label with no name", "a constant handed on",
        "a label passed some other way", "no label at all", "a JavaScript value",
        "a JavaScript label with no tool", "one name labelled in two files",
        "a dict label with a part handed in", "a call label with a part handed in"])
def test_the_reader_fails_on_a_label_it_cannot_read(tmp_path, files):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    with pytest.raises(AssertionError):
        shipped_labels(tmp_path)


def test_the_reader_ties_each_shape_to_its_function(tmp_path):
    (tmp_path / "server.py").write_text(
        "_W = ToolAnnotations(readOnlyHint=False, destructiveHint=True)\n"
        "A = Tool(name='a', annotations=ToolAnnotations(readOnlyHint=True))\n"
        "B = Tool(name='b', annotations=_W)\n"
        "@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))\n"
        "def c():\n    pass\n"
        "@mcp.tool('h', annotations=ToolAnnotations(readOnlyHint=False))\n"
        "def named_by_position():\n    pass\n"
        "TABLE = {'d': {'description': '', 'annotations': {'readOnlyHint': False}}}\n"
        "E = {'name': 'e', 'inputSchema': {}, 'annotations': {'destructiveHint': True}}\n"
        "F = [Tool(name=n, annotations=ToolAnnotations(**s['annotations'])) for n, s in TABLE.items()]\n")
    (tmp_path / "studio.js").write_text(
        "export const TOOLS = [\n  {\n    name: \"g\",\n    annotations: { readOnlyHint: true, openWorldHint: false },\n  },\n];\n")
    assert shipped_labels(tmp_path) == {
        "a": {"readOnlyHint": True}, "b": {"readOnlyHint": False, "destructiveHint": True},
        "c": {"readOnlyHint": True}, "d": {"readOnlyHint": False}, "e": {"destructiveHint": True},
        "g": {"readOnlyHint": True, "openWorldHint": False}, "h": {"readOnlyHint": False}}

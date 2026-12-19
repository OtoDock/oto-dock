#!/usr/bin/env python3
"""The sentences a Python server sends, read from its sources as syntax.

A sentence leaves the server in one of six ways (its kind):

  refusal       an HTTP answer's detail: an HTTPException, a helper that
                builds one, an exception whose own words an answer carries
  socket        the error text of a WebSocket frame, or its close reason
  answer        the words of an answer that is no refusal by its status: a
                dictionary's ``error``, ``reason`` or ``message``
  notification  the title and the body of a notification
  email         the subject and the body of an e-mail
  page          the text of a page the server draws itself
  loose         a whole sentence in the code that nothing was seen to send:
                the net under the six, so that a sentence sent in a way this
                reader does not know is counted and never lost

The reader starts where a text leaves (an ``HTTPException(...)``, an error
frame) and follows it back to where it is written: a name, a constant of
another module, a function that returns it, a helper's parameter, an
exception's words. So a sentence is found where a person would change it.
What cannot be followed is counted as unread with the expression that stopped
it, never guessed.

  python_sentences.py ROOT            the count per kind and what is unread
  python_sentences.py ROOT --json     every sentence, one JSON object a line

A sentence's id is its file, the function or the constant it is written in
and a hash of its text, so a moved line keeps its id. Standard library only,
Python 3.10 or later.
"""
from __future__ import annotations

import argparse
import ast
import builtins
import gc
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

# The server's tree and the folders of it that send nothing.
SERVER = "proxy"
LEFT_OUT = ("tests", "venv", ".venv", "node_modules", "__pycache__")
LOOSE = "loose"
KINDS = ("refusal", "socket", "answer", "notification", "email", "page", LOOSE)
# How a text reaches the place it is sent from.
SENT, PASSED, RAISED, BUILTIN = "sent", "passed", "raised", "raised as a builtin"
# A title or a subject: a label, which needs no full stop.
TITLE = "title"

# The calls that send a text: the name called, then each text argument as
# (keyword, position), the kind and the argument that carries the status.
# A method is named by its last part alone.
SENDERS: dict[str, tuple[str, tuple[tuple[str, int | None], ...], tuple[str, int] | None]] = {
    "HTTPException": ("refusal", (("detail", 1),), ("status_code", 0)),
    "fire_notification": ("notification", (("title", 0), ("body", 1)), None),
    "fire_from_thread": ("notification", (("title", None), ("body", None)), None),
    "fire_ephemeral": ("notification", (("title", 1), ("body", 2)), None),
    "Outcome": ("answer", (("text", 1),), None),
    "_placeholder": ("page", (("message", 0),), None),
    "create_delivery": ("notification", (("title", None), ("body", None)), None),
    "send_email": ("email", (("subject", 1), ("html_body", 2)), None),
    "MIMEText": ("email", (("_text", 0),), None),
    "_error_html": ("page", (("message", 1), ("error", None)), None),
    "_notice_html": ("page", (("title", 0), ("message", 1)), None),
    "HTMLResponse": ("page", (("content", 0),), ("status_code", 1)),
    "JSONResponse": ("refusal", (("content", 0),), ("status_code", 1)),
}
ANSWER_KEYS = ("detail", "message")
# An object detail's keys that hold words. A ``code`` or an ``error`` key
# names the case for a program.
WORD_KEYS = ("message", "detail", "reason", "sentence", "problems", "warning", "hint", "error")
# A frame that refuses: a dictionary with a ``type`` and one of these keys.
FRAME_KEYS = ("message", "error", "sentence", "refusal", "reason")
# An answer's keys that hold words, and the folders whose dictionaries answer.
ANSWER_WORDS = ("error", "reason", "message", "warning", "notice", "refusal", "sentence")
ANSWER_FOLDERS = ("proxy/api/", "proxy/ws/", "proxy/services/")
SOCKET_FOLDER = "proxy/ws/"
# The core's frames (a dictionary with a type): what a chat's page and the
# otodock command show. The rest are between programs.
CORE_FOLDER = "proxy/core/"
BETWEEN_PROGRAMS = frozenset(("send_message", "http_response", "mcp_gateway_token", "user"))
# Wrappers a text passes through unchanged, as far as its words go.
SAME_TEXT = {"strip", "rstrip", "lstrip", "capitalize", "title", "lower", "upper", "replace", "removesuffix",
             "removeprefix", "dedent", "escape", "str", "cast", "to_thread", "run_db", "_short", "format", "format_map"}
# The builtin exceptions whose words are followed through a call graph, since
# any code may raise one.
BUILTIN_EXCEPTIONS = frozenset(n for n in dir(builtins) if n.endswith(("Error", "Exception")) or n in ("StopIteration",))
BASE_EXCEPTIONS = ("Exception", "BaseException")
DEPTH = 7
SPREAD = 8           # texts one expression may stand for
BROAD = 3            # definitions a bare method name may mean
TRY_REACH = 5        # calls below a try body an exception's words are followed


@dataclass(frozen=True)
class Sentence:
    file: str
    function: str          # the function, or the constant or class, the text is written in
    text: str              # a value put into it shows as {its expression}
    line: int
    kinds: tuple[str, ...]
    statuses: tuple[int, ...]
    built: bool
    hows: tuple[str, ...] = ()      # sent where it is sent from, given to a helper, raised, raised as a builtin
    senders: tuple[str, ...] = ()   # the functions that send, pass or raise it, as file:function
    catchers: tuple[str, ...] = ()  # for a raised one: the functions that catch it and send its words

    @property
    def plain(self) -> str:
        """The text with every value as {x}: what the rules read."""
        return re.sub(r"\{[^{}]*\}", "{x}", self.text)

    @property
    def id(self) -> str:
        digest = hashlib.sha1(self.plain.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
        return f"{self.file}:{self.function}:{digest}"


def is_words(text: str) -> bool:
    """Whether a text is words for a reader: two at least, or one beside a
    value. A single word, a path or an address is a code a program matches."""
    parts = re.sub(r"\{[^{}]*\}", "{x}", text).split()
    words = [part for part in parts if re.search(r"[^\W\d_]{2,}", part.replace("{x}", ""))]
    return len(words) >= 2 or (len(words) == 1 and len(parts) >= 2)


@dataclass
class Function:
    module: Module
    name: str                        # dotted: Class.method, outer.inner
    node: ast.AST                    # FunctionDef, AsyncFunctionDef, or the module itself
    cls: str = ""
    parent: Function | None = None
    nodes: list[ast.AST] = field(default_factory=list)      # its own nodes, inner functions left out
    inner: dict[str, Function] = field(default_factory=dict)
    assigned: dict[str, list] = field(default_factory=dict)  # name -> [(value, index or None)]
    caught: dict[str, list] = field(default_factory=dict)    # name -> [(handler, try)]
    key: str = ""

    def __post_init__(self) -> None:
        self.key = f"{self.module.rel}:{self.name}"

    def params(self) -> list[str]:
        args = getattr(self.node, "args", None)
        if args is None:
            return []
        return [a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]]

    def positional(self) -> list[str]:
        args = self.node.args
        return [a.arg for a in [*args.posonlyargs, *args.args]]


@dataclass
class Module:
    rel: str
    name: str
    tree: ast.Module
    bound: dict[str, str] = field(default_factory=dict)       # local name -> dotted name
    constants: dict[str, ast.AST] = field(default_factory=dict)
    functions: dict[str, Function] = field(default_factory=dict)
    classes: dict[str, ast.ClassDef] = field(default_factory=dict)
    stars: list[str] = field(default_factory=list)            # the modules it imports whole (import *)
    top: Function | None = None


@dataclass(frozen=True)
class Found:
    """One text an expression may stand for, or why it cannot be followed."""
    what: str                        # text, param, caught, raised, unread
    module: Module | None = None
    owner: str = ""
    line: int = 0
    text: str = ""
    built: bool = False
    function: Function | None = None  # param and caught: where the name lives
    name: str = ""


def _absolute(node: ast.ImportFrom, module: str, package: bool) -> str:
    parts = module.split(".") if module else []
    base = parts if package else parts[:-1]
    base = base[:len(base) - (node.level - 1)] if node.level else []
    return ".".join([*base, *([node.module] if node.module else [])]) if node.level else (node.module or "")


class Program:
    """Every module of the server, its functions, calls and exceptions."""

    def __init__(self, root: Path, server: str = SERVER) -> None:
        self.root = root
        self.server = server
        self.modules: dict[str, Module] = {}
        self.by_rel: dict[str, Module] = {}
        gc.disable()      # a tree is live until the end: collecting it is wasted time
        try:
            for path in sorted((root / server).rglob("*.py")):
                rel = path.relative_to(root).as_posix()
                if any(part in LEFT_OUT for part in path.relative_to(root).parts):
                    continue
                self._read(path, rel)
        finally:
            gc.enable()
        for module in self.modules.values():
            self._stars(module)
        self.methods: dict[str, list[Function]] = defaultdict(list)
        self.functions: list[Function] = []
        for module in self.modules.values():
            for function in module.functions.values():
                self.functions.append(function)
                if function.cls:
                    self.methods[function.name.rsplit(".", 1)[-1]].append(function)
            self.functions.append(module.top)
        self.by_key = {function.key: function for function in self.functions}
        self._bases = self._class_bases()
        # A field's name -> the classes that hold it.
        self.holders: dict[str, list[str]] = defaultdict(list)
        for module in self.modules.values():
            for cls, node in module.classes.items():
                for part in node.body:
                    if isinstance(part, ast.AnnAssign) and isinstance(part.target, ast.Name):
                        self.holders[part.target.id].append(f"{module.name}:{cls}")
        self._calls: dict[str, list[tuple[Function, ast.Call]]] | None = None
        self._edges: dict[str, set[str]] | None = None
        self._tables: dict[str, list[Function]] = {}

    # --- reading ---------------------------------------------------------------

    def _read(self, path: Path, rel: str) -> None:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            raise ValueError(f"{rel}:{exc.lineno}: this Python cannot parse it ({exc.msg})") from exc
        dotted = rel[len(self.server) + 1:].removesuffix(".py").replace("/", ".")
        package = dotted.endswith("__init__")
        name = dotted.removesuffix("__init__").rstrip(".")
        module = Module(rel, name, tree)
        module.top = Function(module, "<module>", tree)
        for part in tree.body:
            self._visit(module, part, module.top, "", "", package)
        self.modules[name] = module
        self.by_rel[rel] = module

    def _stars(self, module: Module) -> None:
        """Bind the names ``import *`` brings."""
        while module.stars:
            source = self.modules.get(module.stars.pop())
            if source is None:
                continue
            self._stars(source)
            for name in [*source.constants, *source.functions, *source.classes, *source.bound]:
                if "." not in name:
                    module.bound.setdefault(name, f"{source.name}.{name}")

    def _visit(self, module: Module, node: ast.AST, owner: Function, scope: str, cls: str, package: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = f"{scope}.{node.name}" if scope else node.name
            inner = Function(module, name, node, cls, owner)
            module.functions[name] = inner
            if not cls:
                owner.inner[node.name] = inner
            # A decorator and a default belong to the scope around it.
            for part in [*node.decorator_list, *node.args.defaults, *(d for d in node.args.kw_defaults if d)]:
                self._visit(module, part, owner, scope, cls, package)
            for part in node.body:
                self._visit(module, part, inner, name, "", package)
            return
        if isinstance(node, ast.ClassDef):
            name = f"{scope}.{node.name}" if scope else node.name
            module.classes[name] = node
            for part in [*node.decorator_list, *node.bases, *node.body]:
                self._visit(module, part, owner, name, name, package)
            return
        self._note(module, node, owner, package, constant=owner is module.top and not cls)
        for child in ast.iter_child_nodes(node):
            self._visit(module, child, owner, scope, cls, package)

    def _note(self, module: Module, node: ast.AST, owner: Function, package: bool, constant: bool) -> None:
        owner.nodes.append(node)
        if isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.split(".")[0]
                module.bound.setdefault(alias.asname or head, alias.name if alias.asname else head)
        elif isinstance(node, ast.ImportFrom):
            source = _absolute(node, module.name, package)
            for alias in node.names:
                if alias.name == "*":
                    module.stars.append(source)
                else:
                    module.bound.setdefault(alias.asname or alias.name, f"{source}.{alias.name}".lstrip("."))
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if value is None:
                    continue
                if isinstance(target, ast.Name):
                    owner.assigned.setdefault(target.id, []).append((value, None))
                    if constant:
                        module.constants[target.id] = value
                elif isinstance(target, (ast.Tuple, ast.List)):
                    for index, part in enumerate(target.elts):
                        if isinstance(part, ast.Name):
                            owner.assigned.setdefault(part.id, []).append((value, index))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            if isinstance(node.target, ast.Name):
                owner.assigned.setdefault(node.target.id, []).append((node.iter, None))
            elif isinstance(node.target, ast.Tuple) and isinstance(node.iter, (ast.Tuple, ast.List)):
                for index, part in enumerate(node.target.elts):
                    if isinstance(part, ast.Name):
                        owner.assigned.setdefault(part.id, []).extend(
                            (one.elts[index], None) for one in node.iter.elts
                            if isinstance(one, ast.Tuple) and len(one.elts) > index)
        elif isinstance(node, ast.Call):
            # A list of problems: what is put in it.
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("append", "add") and node.args \
                    and isinstance(node.func.value, ast.Name):
                owner.assigned.setdefault(node.func.value.id, []).append((node.args[0], None))
        elif isinstance(node, ast.Try):
            for handler in node.handlers:
                if handler.name:
                    owner.caught.setdefault(handler.name, []).append((handler, node))

    # --- names -------------------------------------------------------------------

    def dotted(self, node: ast.AST, function: Function) -> str:
        """What a name or an attribute chain names, as a dotted path, or ''."""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return ""
        parts.append(node.id)
        parts.reverse()
        module = function.module
        head = parts[0]
        scope: Function | None = function
        while scope is not None:
            if head in scope.inner and len(parts) == 1:
                return f"{module.name}:{scope.inner[head].name}"
            if scope is not module.top and (head in scope.assigned or head in scope.params()):
                return ""
            scope = scope.parent
        if head in module.functions or head in module.classes or head in module.constants:
            return f"{module.name}:" + ".".join(parts)
        if head in module.bound:
            return self._through(".".join([module.bound[head], *parts[1:]]))
        return head if hasattr(builtins, head) and len(parts) == 1 else ""

    def _through(self, dotted: str, depth: int = 0) -> str:
        """An imported dotted name as module:name, through every re-export."""
        parts = dotted.split(".")
        for cut in range(len(parts), 0, -1):
            module = self.modules.get(".".join(parts[:cut]))
            if module is None:
                continue
            rest = parts[cut:]
            if not rest:
                return module.name
            if rest[0] in module.functions or rest[0] in module.classes or rest[0] in module.constants:
                return f"{module.name}:" + ".".join(rest)
            if rest[0] in module.bound and depth < 6:
                return self._through(".".join([module.bound[rest[0]], *rest[1:]]), depth + 1)
            return f"{module.name}:" + ".".join(rest)
        return dotted

    def find(self, dotted: str) -> tuple[Module | None, str]:
        module, _, name = dotted.partition(":")
        return self.modules.get(module), name

    def function_of(self, node: ast.AST, function: Function) -> list[Function]:
        """The functions a called or passed expression may be."""
        dotted = self.dotted(node, function)
        if dotted:
            module, name = self.find(dotted)
            if module is None:
                return []
            if name in module.functions:
                return [module.functions[name]]
            if name in module.classes:
                found = self._method(f"{module.name}:{name}", "__init__")
                return [found] if found else []
            head, _, tail = name.rpartition(".")
            if head in module.classes and (found := self._method(f"{module.name}:{head}", tail)):
                return [found]
            if tail and head in module.constants:      # an object a module holds: its method by name
                return self._by_name(tail, function)
            return []
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in ("self", "cls") and (cls := self._class_around(function)):
                found = self._method(f"{function.module.name}:{cls}", node.attr)
                if found:
                    return [found]
            return self._by_name(node.attr, function)
        return []

    def _class_around(self, function: Function | None) -> str:
        while function is not None:
            if function.cls:
                return function.cls
            function = function.parent
        return ""

    def _by_name(self, name: str, function: Function) -> list[Function]:
        """A method called on an object nothing names: the ones of that name,
        of the modules this one imports or stands beside."""
        found = self.methods.get(name, [])
        if not found or len(found) > BROAD or name in _COMMON_METHODS:
            return []
        module = function.module
        near = {target.rpartition(".")[0] for target in module.bound.values()} | set(module.bound.values())
        beside = module.rel.rpartition("/")[0]
        return [one for one in found if one.module.name in near or one.module.rel.rpartition("/")[0] == beside]

    # --- classes -----------------------------------------------------------------

    def _class_bases(self) -> dict[str, list[str]]:
        bases: dict[str, list[str]] = {}
        for module in self.modules.values():
            for name, node in module.classes.items():
                bases[f"{module.name}:{name}"] = [b for b in (self.dotted(base, module.top) for base in node.bases) if b]
        return bases

    def _method(self, cls: str, name: str, depth: int = 0) -> Function | None:
        module, class_name = self.find(cls)
        if module is None or depth > 6:
            return None
        found = module.functions.get(f"{class_name}.{name}")
        if found:
            return found
        for base in self._bases.get(cls, []):
            found = self._method(base, name, depth + 1)
            if found:
                return found
        return None

    def ancestors(self, cls: str) -> set[str]:
        seen: set[str] = set()
        queue = deque([cls])
        while queue:
            one = queue.popleft()
            for base in self._bases.get(one, []):
                if base not in seen:
                    seen.add(base)
                    queue.append(base)
        return seen

    def subclasses(self, cls: str) -> set[str]:
        return {name for name in self._bases if cls in self.ancestors(name)}

    # --- calls -----------------------------------------------------------------------

    def calls(self) -> dict[str, list[tuple[Function, ast.Call]]]:
        """Every call by what it names: a function's key, a class, or the
        last part of a name that is neither."""
        if self._calls is None:
            found: dict[str, list[tuple[Function, ast.Call]]] = defaultdict(list)
            for function in self.functions:
                for node in function.nodes:
                    if not isinstance(node, ast.Call):
                        continue
                    for key in self.call_names(node, function):
                        found[key].append((function, node))
            self._calls = found
        return self._calls

    def call_names(self, call: ast.Call, function: Function) -> list[str]:
        dotted = self.dotted(call.func, function)
        keys = []
        if dotted:
            module, name = self.find(dotted)
            if module is not None and name in module.classes:
                keys.append("class " + f"{module.name}:{name}")
        keys += ["function " + target.key for target in self.function_of(call.func, function)]
        last = _last_name(call)
        if last:
            keys.append("name " + last)
        # run_db(send, text), to_thread(send, text): the call of its first argument.
        if last in ("run_db", "to_thread", "run_in_executor", "partial", "fire_and_forget") and call.args:
            at = 1 if last == "run_in_executor" else 0
            if len(call.args) > at:
                keys += ["passed " + target.key for target in self.function_of(call.args[at], function)]
        return keys

    def edges(self) -> dict[str, set[str]]:
        """Each function's key and the functions its body names: called,
        passed on, or written inside it."""
        if self._edges is None:
            out: dict[str, set[str]] = {}
            for function in self.functions:
                mine: set[str] = set()
                later = {id(inner) for node in function.nodes if isinstance(node, ast.Call)
                         and _last_name(node) in _BACKGROUND for inner in ast.walk(node)}
                for node in function.nodes:
                    if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load) \
                            and id(node) not in later:
                        mine.update(target.key for target in self.function_of(node, function) or self._listed(node, function))
                mine.discard(function.key)
                out[function.key] = mine
            self._edges = out
        return self._edges

    def _listed(self, node: ast.AST, function: Function) -> list[Function]:
        """The functions a module's list or table of them names."""
        module, name = self.find(self.dotted(node, function))
        value = module.constants.get(name) if module is not None else None
        if not isinstance(value, (ast.Tuple, ast.List, ast.Dict, ast.Set)):
            return []
        key = f"{module.name}:{name}"
        if key not in self._tables:
            self._tables[key] = [target for one in ast.walk(value) if isinstance(one, (ast.Name, ast.Attribute))
                                 for target in self.function_of(one, module.top)]
        return self._tables[key]

    def reach(self, start: str, limit: int = 99) -> set[str]:
        """Every function below ``start`` in the call graph, itself too."""
        edges = self.edges()
        seen = {start}
        queue = deque([(start, 0)])
        while queue:
            key, depth = queue.popleft()
            if depth >= limit:
                continue
            for target in edges.get(key, ()):
                if target not in seen:
                    seen.add(target)
                    queue.append((target, depth + 1))
        return seen


# Calls whose words are for a log, a command line or the code itself.
_QUIET = frozenset(("add_argument", "ArgumentParser", "deprecated", "Field", "TypeVar", "compile", "assert_never"))
_QUIET_OWNER = re.compile(r"^(?:_?log|_?logger|logging|warnings|audit_log)\b")
# A list that carries one of those names is no logger.
_GROWS = frozenset(("append", "extend", "insert", "add"))
# A sentence as a person reads one: a capital, a value or a sign before it
# (a warning's triangle), and a full stop.
_WHOLE = re.compile(r"[A-Z\"'\u201c{\u2190-\u2bff\U0001f300-\U0001faff].*[.!?]$", re.S)
# What hands work to the background: its failure is nobody's answer.
_BACKGROUND = frozenset(("spawn", "create_task", "ensure_future", "fire_and_forget", "add_task", "Thread", "start_soon",
                         "call_soon_threadsafe", "run_coroutine_threadsafe", "call_later"))
# Method names so common that the name alone says nothing about the object.
_COMMON_METHODS = frozenset((
    "get set add pop append extend update remove close open read write send start stop run items keys values join split "
    "strip format replace encode decode copy clear exists mkdir unlink stat resolve commit rollback execute fetchone "
    "fetchall cancel done result wait acquire release put load save delete create check list find name path text json "
    "status reset touch match search group sub lower upper title connect disconnect handle process dispatch register "
    "refresh sync flush index insert sort count ping info warning error debug exception log notify emit call").split())


def _last_name(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


# --- following a text back --------------------------------------------------------


class Reader:
    """Every sentence of a program, and every text that could not be followed."""

    def __init__(self, program: Program) -> None:
        self.program = program
        self.unread: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)   # (why, expression) -> places
        self.places: Counter = Counter()      # (kind, read / in part / not) -> the places that send
        self._rows: dict[tuple[str, str, str], dict] = {}
        self._sites_seen: set = set()
        self.catching: dict[tuple[str, str], set[str]] = defaultdict(set)   # (class, kind) -> the functions
        self.missed: list[tuple[str, str, int, str]] = []    # a place that sends a text nobody could read
        self._queue: deque = deque()
        self._read_nodes: set[int] = set()      # the nodes whose words a sentence holds

    # --- the sites -------------------------------------------------------------------

    def sentences(self) -> list[Sentence]:
        program = self.program
        refusals = {"HTTPException"} | {
            name for name in program._bases
            if any(base.rpartition(".")[2].rpartition(":")[2] == "HTTPException" for base in program.ancestors(name))}
        for function in program.functions:
            for node in function.nodes:
                if isinstance(node, ast.Call):
                    self._call(node, function, refusals)
                elif isinstance(node, ast.Dict) and function.module.rel.startswith((*ANSWER_FOLDERS, CORE_FOLDER)):
                    self._answer(node, function)
                elif isinstance(node, ast.Assign) and function.module.rel.startswith(SOCKET_FOLDER):
                    # frame["reason"] = why
                    for target in node.targets:
                        if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) \
                                and target.slice.value in FRAME_KEYS:
                            self._site(node.value, function, "socket", (), function)
        while self._queue:
            self._follow(*self._queue.popleft())
        out = []
        for (file, owner, _hash), row in self._rows.items():
            out.append(Sentence(file, owner, row["text"], row["line"], tuple(sorted(row["kinds"])),
                                tuple(sorted(row["statuses"])), row["built"], tuple(sorted(row["hows"])),
                                tuple(sorted(row["senders"])), tuple(sorted(self._catchers(row)))))
        out += self._loose(out)
        return sorted(out, key=lambda s: (s.file, s.line, s.text))

    def _loose(self, found: list[Sentence]) -> list[Sentence]:
        """The whole sentences of the code that are none of ``found``, nor a
        part of one: no docstring, no log line, no command line's help."""
        known = "\n".join(one.plain for one in found)
        loaded = self._loaders()
        rows: dict[tuple[str, str, str], Sentence] = {}
        for function in self.program.functions:
            quiet: set[int] = set()
            for node in function.nodes:
                if isinstance(node, ast.Call) and (_last_name(node) in _QUIET or (
                        _last_name(node) not in _GROWS and _QUIET_OWNER.match(ast.unparse(node.func)))):
                    quiet.update(id(one) for one in ast.walk(node))
                elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                    quiet.add(id(node.value))
            names = {id(one): name for name, value in function.module.constants.items() for one in ast.walk(value)} \
                if function.name == "<module>" else {}
            for node in function.nodes:
                if id(node) in quiet or id(node) in self._read_nodes:
                    continue
                if isinstance(node, ast.JoinedStr):
                    quiet.update(id(one) for one in ast.walk(node))
                    text = "".join(str(part.value) if isinstance(part, ast.Constant) else
                                   "{" + re.sub(r"[{}]", "", ast.unparse(part.value)) + "}" for part in node.values)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    text = node.value
                else:
                    continue
                text = re.sub(r"\s+", " ", text).strip()
                owner = names.get(id(node), function.name)
                senders = loaded.get(f"{function.module.name}:{owner}", ()) if id(node) in names else (function.key,)
                one = Sentence(function.module.rel, owner, text, node.lineno, (LOOSE,), (), "{" in text, (SENT,),
                               tuple(senders))
                if _WHOLE.match(one.plain) and len(text) <= 400 and len(one.plain.split()) >= 3 and one.plain not in known:
                    rows.setdefault((one.file, owner, one.plain), one)
        return list(rows.values())

    def _loaders(self) -> dict[str, list[str]]:
        """A module's constant -> the functions that name it."""
        out: dict[str, set[str]] = defaultdict(set)
        for function in self.program.functions:
            if function.name == "<module>":
                continue
            for node in function.nodes:
                if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                    module, name = self.program.find(self.program.dotted(node, function))
                    if module is not None and name in module.constants:
                        out[f"{module.name}:{name}"].add(function.key)
        return {key: sorted(keys) for key, keys in out.items()}

    def _call(self, call: ast.Call, function: Function, refusals: set[str]) -> None:
        last = _last_name(call)
        sender = SENDERS.get(last)
        cls = f"{function.module.name}:{self.program._class_around(function)}"
        if sender is None and (self.program.dotted(call.func, function) in refusals
                               or (last == "__init__" and cls in refusals)):
            sender = SENDERS["HTTPException"]
        if sender is not None:
            kind, arguments, status = sender
            codes = self._status(call, status)
            for keyword, position in arguments:
                value = self._argument(call, keyword, position)
                if value is None:
                    continue
                # A JSON answer is a refusal by the key its text stands under.
                parts = [value] if last != "JSONResponse" else \
                    self._values(value, ANSWER_KEYS) if isinstance(value, ast.Dict) else []
                how = TITLE if keyword in ("title", "subject") else SENT
                for part in parts:
                    self._site(part, function, kind, codes, function, how)
        elif last in ("_send_error", "send_error") and call.args:
            self._site(call.args[0], function, "socket", (), function)
        elif last == "update" and function.module.rel.startswith(SOCKET_FOLDER):
            # A frame's fields, given after it was made.
            for one in call.keywords:
                if one.arg in FRAME_KEYS:
                    self._site(one.value, function, "socket", (), function)
        elif last == "close" and function.module.rel.startswith(SOCKET_FOLDER):
            value = self._argument(call, "reason", None)
            if value is not None:
                self._site(value, function, "socket", (), function)

    def _answer(self, node: ast.Dict, function: Function) -> None:
        """The words of a frame or of an answer's dictionary."""
        if function.module.rel.startswith((SOCKET_FOLDER, CORE_FOLDER)):
            types = self._values(node, ("type",))
            if types and not (isinstance(types[0], ast.Constant) and types[0].value in BETWEEN_PROGRAMS):
                for value in self._values(node, FRAME_KEYS):
                    self._site(value, function, "socket", (), function)
            return
        for value in self._values(node, ANSWER_WORDS):
            # Its own words alone: what a name holds is as often a log's, a
            # model's or another server's.
            if isinstance(value, (ast.Constant, ast.JoinedStr, ast.IfExp)) and _may_be_words(value):
                self._site(value, function, "answer", (), function)

    @staticmethod
    def _values(node: ast.Dict, keys: tuple) -> list[ast.AST]:
        return [value for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and key.value in keys]

    @staticmethod
    def _argument(call: ast.Call, keyword: str, position: int | None) -> ast.AST | None:
        for one in call.keywords:
            if one.arg == keyword:
                return one.value
        if position is not None and len(call.args) > position and not any(
                isinstance(a, ast.Starred) for a in call.args[:position + 1]):
            return call.args[position]
        return None

    def _status(self, call: ast.Call, status: tuple[str, int] | None) -> tuple[int, ...]:
        if status is None:
            return ()
        node = self._argument(call, *status)
        return tuple(sorted({n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, int)
                             and 100 <= n.value < 600})) if node is not None else ()

    def _catchers(self, row: dict) -> set[str]:
        return {key for one in row["classes"] for key in self.catching[one]} if row["hows"] == {RAISED} else set()

    def _site(self, value: ast.AST, function: Function, kind: str, statuses: tuple, sender: Function,
              how: str = SENT, cls: str = "") -> None:
        mark = (id(value), kind, sender.key)
        if mark not in self._sites_seen:
            self._sites_seen.add(mark)
            self._queue.append((value, function, kind, statuses, sender, how, cls))

    # --- following -------------------------------------------------------------------

    def _follow(self, value: ast.AST, function: Function, kind: str, statuses: tuple, sender: Function,
                how: str, cls: str) -> None:
        outcome = self.texts(value, function)
        if how in (SENT, TITLE):
            lost = sum(found.what == "unread" for found in outcome)
            read = "read" if not lost else "in part" if lost < len(outcome) else "not"
            self.places[kind, read] += 1
            if read == "not":
                self.missed.append((kind, function.key, getattr(value, "lineno", 0), ast.unparse(value)[:80]))
        if not outcome and not (isinstance(value, ast.Constant) and not value.value):
            outcome = [Found("unread", name="no text", text=ast.unparse(value)[:60])]
        for found in outcome:
            if found.what == "text":
                self._keep(found, kind, statuses, sender, how, cls)
            elif found.what == "param":
                self._callers(found, kind, statuses)
            elif found.what == "caught":
                self._caught(found, kind, statuses, sender)
            elif found.what == "raised":
                self._classes(found.name, function, kind, statuses)
            else:
                self.unread[(found.name, found.text)].append((function.key, getattr(value, "lineno", 0)))

    def _keep(self, found: Found, kind: str, statuses: tuple, sender: Function, how: str,
              cls: str) -> None:
        text = re.sub(r"\s+", " ", found.text).strip()
        if kind in ("email", "page") and "<" in text:
            for part in _page_texts(found.text):
                if is_words(part):
                    self._row(found, part, kind, statuses, sender, how, cls)
            return
        if text and re.search(r"[^\W\d_]", re.sub(r"\{[^{}]*\}", "", text)):
            self._row(found, text, kind, statuses, sender, how, cls)

    def _row(self, found: Found, text: str, kind: str, statuses: tuple, sender: Function, how: str,
              cls: str) -> None:
        plain = re.sub(r"\{[^{}]*\}", "{x}", text)
        key = (found.module.rel, found.owner, plain)
        row = self._rows.setdefault(key, {"text": text, "line": found.line, "kinds": set(), "statuses": set(),
                                          "built": found.built, "hows": set(), "senders": set(),
                                          "classes": set()})
        row["hows"].add(how)
        if cls:
            row["classes"].add((cls, kind))
        row["kinds"].add(kind)
        row["statuses"].update(statuses)
        row["senders"].add(sender.key)

    def _callers(self, found: Found, kind: str, statuses: tuple) -> None:
        """A text a helper takes as a parameter: what each caller passes."""
        helper = found.function
        calls = self.program.calls()
        names = [*(("function " + helper.key),)]
        mark = (helper.key, found.name, kind)
        if mark in self._sites_seen:
            return
        self._sites_seen.add(mark)
        sites = [(where, call, 0) for where, call in calls.get(names[0], [])]
        sites += [(where, call, 1) for where, call in calls.get("passed " + helper.key, [])]
        params = helper.positional()
        shift = 1 if params and params[0] in ("self", "cls") else 0
        at = params.index(found.name) - shift if found.name in params else None
        default = _default_of(helper, found.name)
        for where, call, offset in sites:
            codes = statuses or self._status_words(call)
            value = self._argument(call, found.name, at + offset if at is not None and at >= 0 else None)
            if value is not None:
                self._site(value, where, kind, codes, where, PASSED)
        if default is not None:
            self._site(default, helper, kind, statuses, helper, PASSED)
        if not sites and default is None:
            self.unread[("no caller found", found.name)].append((helper.key, getattr(helper.node, "lineno", 0)))

    @staticmethod
    def _status_words(call: ast.Call) -> tuple[int, ...]:
        return tuple(sorted({a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, int)
                             and not isinstance(a.value, bool) and 400 <= a.value < 600}))

    def _caught(self, found: Found, kind: str, statuses: tuple, sender: Function) -> None:
        """An exception's own words: every place that raises it."""
        function = found.function
        for handler, attempt in function.caught.get(found.name, []):
            types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
            for one in types:
                named = self.program.dotted(one, function) if one is not None else "BaseException"
                last = named.rpartition(":")[2].rpartition(".")[2]
                if named in self.program._bases:
                    self._classes(named, function, kind, statuses)
                elif last in BUILTIN_EXCEPTIONS and last not in BASE_EXCEPTIONS:
                    self._builtin(last, attempt, function, kind, statuses, sender)
                else:
                    self.unread[("an exception's own words", last or "any exception")].append(
                        (function.key, handler.lineno))

    def _classes(self, named: str, catcher: Function, kind: str, statuses: tuple) -> None:
        for cls in {named} | self.program.subclasses(named):
            self.catching[cls, kind].add(catcher.key)
            self._raised(cls, kind, statuses)

    def _raised(self, cls: str, kind: str, statuses: tuple) -> None:
        mark = ("raised", cls, kind)
        if mark in self._sites_seen:
            return
        self._sites_seen.add(mark)
        module, name = self.program.find(cls)
        for where, call in self.program.calls().get("class " + cls, []):
            for value in [*call.args, *(k.value for k in call.keywords if k.arg not in ("code", "status"))]:
                if _may_be_words(value):
                    self._site(value, where, kind, self._status_words(call) or statuses, where, RAISED, cls)
        # The words the class itself holds: an attribute, or what its
        # __init__ hands to the exception.
        for node in module.classes[name].body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and _may_be_words(node.value):
                self._site(node.value, module.top, kind, statuses, module.top, RAISED, cls)
        for method in ("__init__", "__str__"):
            function = module.functions.get(f"{name}.{method}")
            for node in function.nodes if function else []:
                if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("__init__"):
                    for value in node.args:
                        if _may_be_words(value):
                            self._site(value, function, kind, statuses, function, RAISED, cls)
                elif isinstance(node, ast.Return) and method == "__str__" and node.value is not None:
                    self._site(node.value, function, kind, statuses, function, RAISED, cls)

    def _builtin(self, name: str, attempt: ast.Try, function: Function, kind: str, statuses: tuple,
                 sender: Function) -> None:
        """A builtin exception's words: the raises a try body reaches."""
        start: set[str] = set()
        inside = {id(node) for part in attempt.body for node in ast.walk(part)}
        for node in function.nodes:
            if id(node) not in inside:
                continue
            if isinstance(node, ast.Raise):
                self._raise(node, name, function, kind, statuses, sender)
            if isinstance(node, (ast.Name, ast.Attribute)):
                start.update(f.key for f in self.program.function_of(node, function))
        seen: set[str] = set()
        for key in start:
            seen |= self.program.reach(key, TRY_REACH)
        for key in sorted(seen):
            one = self.program.by_key[key]
            for node in one.nodes:
                if isinstance(node, ast.Raise):
                    self._raise(node, name, one, kind, statuses, sender)

    def _raise(self, node: ast.Raise, name: str, function: Function, kind: str, statuses: tuple,
               sender: Function) -> None:
        call = node.exc
        if not isinstance(call, ast.Call):
            return
        dotted = self.program.dotted(call.func, function)
        last = dotted.rpartition(":")[2].rpartition(".")[2]
        mine = last == name or (dotted in self.program._bases and
                                name in {b.rpartition(":")[2].rpartition(".")[2] for b in self.program.ancestors(dotted)})
        if not mine:
            return
        for value in call.args:
            if _may_be_words(value):
                self._site(value, function, kind, statuses, sender, BUILTIN)

    # --- what an expression says ------------------------------------------------------

    def texts(self, node: ast.AST, function: Function, depth: int = 0, seen: frozenset = frozenset(),
              owner: str = "") -> list[Found]:
        """Each text ``node`` may stand for, read in ``function``."""
        if depth > DEPTH or (id(node), function.key) in seen:
            return []
        seen |= {(id(node), function.key)}
        where = owner or (function.name if function.name != "<module>" else "<module>")
        line = getattr(node, "lineno", 0)

        def again(one: ast.AST, inside: Function = function, named: str = owner) -> list[Found]:
            return self.texts(one, inside, depth + 1, seen, named)

        def text(words: str, built: bool) -> list[Found]:
            return [Found("text", function.module, where, line, words, built)]

        if isinstance(node, ast.Constant):
            return text(node.value, False) if isinstance(node.value, str) and node.value.strip() else []
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            if isinstance(node, ast.BinOp) and not isinstance(node.op, (ast.Add, ast.Mod)):
                return []
            self._read_nodes.update(id(one) for one in ast.walk(node))
            shapes = self.shapes(node, function, depth)
            carried = [f for part in _placeholders(node) for f in self._carried_name(part, function)]
            out: list[Found] = []
            for shape in shapes[:SPREAD]:
                # A text joined to what a name or a function holds reads as one sentence.
                out += text(shape, "{" in shape or isinstance(node, ast.BinOp) or len(shapes) > 1)
            return out + carried
        if isinstance(node, ast.IfExp):
            return again(node.body) + again(node.orelse)
        if isinstance(node, ast.BoolOp):
            return [f for one in node.values for f in again(one)]
        if isinstance(node, (ast.Await, ast.Starred, ast.FormattedValue)):
            return again(node.value)
        if isinstance(node, ast.NamedExpr):
            return again(node.value)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return [f for one in node.elts for f in again(one)]
        if isinstance(node, ast.Dict):
            values = self._values(node, WORD_KEYS)
            return [f for one in values for f in again(one)]
        if isinstance(node, ast.Subscript):
            return self._subscript(node, function, depth, seen, owner)
        if isinstance(node, ast.Call):
            return self._called(node, function, depth, seen, owner)
        if isinstance(node, ast.Name):
            return self._name(node, function, depth, seen, owner)
        if isinstance(node, ast.Attribute):
            return self._attribute(node, function, depth, seen, owner)
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            return again(node.elt)
        if isinstance(node, (ast.Compare, ast.UnaryOp, ast.Lambda)):
            return []
        return [Found("unread", name="expression", text=type(node).__name__)]

    def _name(self, node: ast.Name, function: Function, depth: int, seen: frozenset, owner: str) -> list[Found]:
        scope: Function | None = function
        top = function.module.top
        while scope is not None and scope is not top:
            if node.id in scope.caught:
                return [Found("caught", function=scope, name=node.id)]
            if node.id in scope.assigned:
                out: list[Found] = []
                for value, index in scope.assigned[node.id]:
                    out += self._assigned(value, index, scope, depth, seen)
                if node.id in scope.params():
                    out.append(Found("param", function=scope, name=node.id))
                return out
            if node.id in scope.params():
                return [Found("param", function=scope, name=node.id)]
            scope = scope.parent
        dotted = self.program.dotted(node, function)
        return self._constant(dotted, node.id, depth, seen)

    def _assigned(self, value: ast.AST, index: int | None, scope: Function, depth: int, seen: frozenset) -> list[Found]:
        if index is None:
            return self.texts(value, scope, depth + 1, seen)
        if isinstance(value, (ast.Tuple, ast.List)):
            return self.texts(value.elts[index], scope, depth + 1, seen) if index < len(value.elts) else []
        while isinstance(value, ast.Await):
            value = value.value
        if isinstance(value, ast.IfExp):
            return self._assigned(value.body, index, scope, depth, seen) + \
                self._assigned(value.orelse, index, scope, depth, seen)
        if isinstance(value, ast.Call):
            return self._returns(value, scope, depth, seen, index)
        if isinstance(value, ast.Subscript):
            module, name = self.program.find(self.program.dotted(value.value, scope))
            table = module.constants.get(name) if module is not None else None
            return [found for one in (table.values if isinstance(table, ast.Dict) else []) for found in
                    self._row_part(one, index, module, name, depth, seen)]
        return []

    def _row_part(self, row: ast.AST, index: int, module: Module, name: str, depth: int, seen: frozenset) -> list[Found]:
        if not isinstance(row, (ast.Tuple, ast.List)) or index >= len(row.elts):
            return []
        return self.texts(row.elts[index], module.top, depth + 1, seen, name)

    def _constant(self, dotted: str, name: str, depth: int, seen: frozenset) -> list[Found]:
        module, rest = self.program.find(dotted) if dotted else (None, "")
        if module is None or rest.partition(".")[0] not in module.constants:
            return [] if name in ("None", "True", "False") else [Found("unread", name="a name", text=name)]
        head = rest.partition(".")[0]
        return self.texts(module.constants[head], module.top, depth + 1, seen, head)

    def _attribute(self, node: ast.Attribute, function: Function, depth: int, seen: frozenset, owner: str) -> list[Found]:
        if isinstance(node.value, ast.Name):
            scope: Function | None = function
            while scope is not None:
                if node.value.id in scope.caught:
                    return [Found("caught", function=scope, name=node.value.id)]
                scope = scope.parent
        if isinstance(node.value, ast.Name) and (cls := self._class_held(node.value.id, function)):
            if self._is_exception(cls):
                return [Found("raised", name=cls)]
            found = self._given(cls, node.attr, depth, seen)
            if found:
                return found
        dotted = self.program.dotted(node, function)
        if dotted:
            module, rest = self.program.find(dotted)
            if module is not None and rest.partition(".")[0] in module.constants and "." not in rest:
                return self._constant(dotted, node.attr, depth, seen)
            if module is not None and (cls := rest.rpartition(".")[0]) in module.classes:
                for part in module.classes[cls].body:
                    if isinstance(part, ast.Assign) and any(isinstance(t, ast.Name) and t.id == node.attr for t in part.targets):
                        return self.texts(part.value, module.top, depth + 1, seen, cls)
        return self._field(node.attr, depth, seen) or [Found("unread", name="an attribute", text=ast.unparse(node))]

    def _is_exception(self, cls: str) -> bool:
        return any(one.rpartition(":")[2].rpartition(".")[2] in BUILTIN_EXCEPTIONS for one in self.program.ancestors(cls))

    def _class_held(self, name: str, function: Function) -> str:
        """The class of the server's a local name holds, by what is written:
        a parameter's annotation, a constructor, or the annotated answer of
        the function it was given by."""
        scope: Function | None = function
        while scope is not None and scope is not function.module.top:
            args = scope.node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                if arg.arg == name and arg.annotation is not None:
                    return self._class_in(arg.annotation, scope)
            for value, index in scope.assigned.get(name, []):
                while isinstance(value, ast.Await):
                    value = value.value
                if index is None and isinstance(value, ast.Call):
                    dotted = self.program.dotted(value.func, scope)
                    if dotted in self.program._bases:
                        return dotted
                    for target in self._targets(value, scope):
                        if getattr(target.node, "returns", None) is not None:
                            return self._class_in(target.node.returns, target)
            scope = scope.parent
        return ""

    def _class_in(self, annotation: ast.AST, function: Function) -> str:
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                annotation = ast.parse(annotation.value, mode="eval").body
            except SyntaxError:
                return ""
        for one in ast.walk(annotation):
            if isinstance(one, (ast.Name, ast.Attribute)) and (named := self.program.dotted(one, function.module.top)) in \
                    self.program._bases:
                return named
        return ""

    def _given(self, cls: str, name: str, depth: int, seen: frozenset) -> list[Found]:
        """What the calls of a class give one of its fields."""
        module, class_name = self.program.find(cls)
        node = module.classes[class_name]
        fields = [part.target.id for part in node.body if isinstance(part, ast.AnnAssign) and isinstance(part.target, ast.Name)]
        out: list[Found] = []
        for where, call in self.program.calls().get("class " + cls, []):
            value = self._argument(call, name, fields.index(name) if name in fields else None)
            if value is not None and _may_be_words(value):
                out += self.texts(value, where, depth + 1, seen)
        return out

    def _field(self, name: str, depth: int, seen: frozenset) -> list[Found]:
        """A field of an object nothing names: what the few classes that hold
        such a field are given."""
        holders = self.program.holders.get(name, [])
        if not holders or len(holders) > BROAD:
            return []
        out = [found for cls in holders for found in self._given(cls, name, depth, seen)]
        return out or [Found("unread", name="an attribute", text="." + name)]

    def _subscript(self, node: ast.Subscript, function: Function, depth: int, seen: frozenset, owner: str) -> list[Found]:
        base = node.value
        dotted = self.program.dotted(base, function)
        module, rest = self.program.find(dotted) if dotted else (None, "")
        if module is not None and rest in module.constants and isinstance(module.constants[rest], ast.Dict):
            return [f for one in module.constants[rest].values for f in self.texts(one, module.top, depth + 1, seen, rest)]
        key = node.slice.value if isinstance(node.slice, ast.Constant) else None
        if isinstance(key, str) and isinstance(base, ast.Name):
            return self._keyed(base, key, function, depth, seen, node)
        if isinstance(key, int) and isinstance(base, ast.Call):
            return self._returns(base, function, depth, seen, key)
        return [Found("unread", name="a key", text=ast.unparse(node))]

    def _keyed(self, base: ast.Name, key: str, function: Function, depth: int, seen: frozenset,
               node: ast.AST) -> list[Found]:
        """``answer["detail"]``: the dictionaries the name was given."""
        out: list[Found] = []
        for value, index in function.assigned.get(base.id, []):
            while isinstance(value, ast.Await):
                value = value.value
            if isinstance(value, ast.Dict) and index is None:
                out += [f for one in self._values(value, (key,)) for f in self.texts(one, function, depth + 1, seen)]
            elif isinstance(value, ast.Call):
                for target in self._targets(value, function):
                    for part in _returned(target):
                        if isinstance(part, ast.Dict):
                            out += [f for one in self._values(part, (key,)) for f in
                                    self.texts(one, target, depth + 1, seen)]
        return out or [Found("unread", name="a key", text=ast.unparse(node))]

    def _targets(self, call: ast.Call, function: Function) -> list[Function]:
        last = _last_name(call)
        if last in ("run_db", "to_thread", "run_in_executor") and call.args:
            at = 1 if last == "run_in_executor" else 0
            passed = call.args[at] if len(call.args) > at else None
            if isinstance(passed, ast.Lambda):
                passed = passed.body
            if isinstance(passed, ast.Call):      # partial(work, ...), lambda: work(...)
                return self._targets(passed, function) if _last_name(passed) != "partial" else (
                    self.program.function_of(passed.args[0], function) if passed.args else [])
            return self.program.function_of(passed, function) if passed is not None else []
        return self.program.function_of(call.func, function)

    def _called(self, node: ast.Call, function: Function, depth: int, seen: frozenset, owner: str) -> list[Found]:
        last = _last_name(node)
        if last in ("run_db", "to_thread", "run_in_executor"):
            return self._returns(node, function, depth, seen, None)
        if last in SAME_TEXT and not self.program.function_of(node.func, function):
            inner = node.func.value if isinstance(node.func, ast.Attribute) and last not in ("escape", "dedent", "cast") \
                else (node.args[1] if last == "cast" and len(node.args) > 1 else node.args[0] if node.args else None)
            return self.texts(inner, function, depth + 1, seen, owner) if inner is not None else []
        if last == "join" and isinstance(node.func, ast.Attribute):
            return [f for one in node.args for f in self.texts(one, function, depth + 1, seen, owner)]
        if last == "get" and isinstance(node.func, ast.Attribute) and node.args:
            out = []
            dotted = self.program.dotted(node.func.value, function)
            module, rest = self.program.find(dotted) if dotted else (None, "")
            if module is not None and isinstance(module.constants.get(rest), ast.Dict):
                for one in module.constants[rest].values:
                    out += self.texts(one, module.top, depth + 1, seen, rest)
            elif isinstance(node.func.value, ast.Name) and isinstance(node.args[0], ast.Constant):
                out += self._keyed(node.func.value, node.args[0].value, function, depth, seen, node)
            for one in node.args[1:]:
                out += self.texts(one, function, depth + 1, seen, owner)
            return out
        if last in ("next", "max", "min", "sorted", "list"):
            return []
        return self._returns(node, function, depth, seen, None)

    def _returns(self, call: ast.Call, function: Function, depth: int, seen: frozenset, index: int | None) -> list[Found]:
        """What the function a call names returns."""
        out: list[Found] = []
        targets = self._targets(call, function)
        for target in targets:
            for value in _returned(target):
                if index is not None:
                    out += self._assigned(value, index, target, depth, seen)
                else:
                    out += self.texts(value, target, depth + 1, seen)
        if not targets:
            return [Found("unread", name="a call", text=ast.unparse(call.func))]
        # A parameter of the function it returns: what this call passes.
        kept = []
        for found in out:
            if found.what == "param" and any(found.function is t for t in targets):
                names = found.function.positional()
                shift = 1 if names and names[0] in ("self", "cls") else 0
                at = names.index(found.name) - shift if found.name in names else None
                value = self._argument(call, found.name, at)
                kept += self.texts(value, function, depth + 1, seen) if value is not None else []
            else:
                kept.append(found)
        return kept

    def _carried_name(self, part: ast.AST, function: Function) -> list[Found]:
        """An exception a sentence quotes: its words are sent too."""
        for node in ast.walk(part):
            if isinstance(node, ast.Name):
                scope: Function | None = function
                while scope is not None:
                    if node.id in scope.caught:
                        return [Found("caught", function=scope, name=node.id)]
                    scope = scope.parent
        return []

    def shapes(self, node: ast.AST, function: Function, depth: int) -> list[str]:
        """A text built from parts as the forms it may take, each value it
        carries as {its expression}."""
        if isinstance(node, ast.Constant):
            return [node.value if isinstance(node.value, str) else str(node.value)]
        if isinstance(node, ast.JoinedStr):
            forms = [""]
            for part in node.values:
                options = self.shapes(part.value, function, depth + 1) if isinstance(part, ast.FormattedValue) \
                    else [str(part.value)]
                forms = [a + b for a in forms for b in options][:SPREAD]
            return forms
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return [a + b for a in self.shapes(node.left, function, depth + 1)
                    for b in self.shapes(node.right, function, depth + 1)][:SPREAD]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return [re.sub(r"%(?:\(\w+\))?[-+ #0]*\d*(?:\.\d+)?[srdif]", "{x}", one)
                    for one in self.shapes(node.left, function, depth + 1)]
        if isinstance(node, ast.IfExp):
            sides = [self.shapes(node.body, function, depth + 1), self.shapes(node.orelse, function, depth + 1)]
            if all(not form.startswith("{") for side in sides for form in side):
                return [form for side in sides for form in side][:SPREAD]
        if depth <= DEPTH and isinstance(node, (ast.Name, ast.Attribute)):
            dotted = self.program.dotted(node, function)
            module, rest = self.program.find(dotted) if dotted else (None, "")
            value = module.constants.get(rest) if module is not None else None
            if isinstance(value, ast.Constant) and isinstance(value.value, (str, int)):
                return [str(value.value)]
            if isinstance(value, (ast.JoinedStr, ast.BinOp)):
                return self.shapes(value, module.top, depth + 1)
            if isinstance(node, ast.Name) and function.name != "<module>":
                given = function.assigned.get(node.id, [])
                words = [v.value for v, i in given if i is None and isinstance(v, ast.Constant) and isinstance(v.value, str)]
                if given and len(words) == len(given):
                    return words[:SPREAD]
        try:
            named = ast.unparse(node)
        except (ValueError, RecursionError):
            named = "x"
        return ["{" + re.sub(r"[{}]", "", named) + "}"]


def _default_of(function: Function, name: str) -> ast.AST | None:
    args = function.node.args
    positional = [*args.posonlyargs, *args.args]
    for arg, default in zip(positional[len(positional) - len(args.defaults):], args.defaults, strict=True):
        if arg.arg == name:
            return default
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if arg.arg == name:
            return default
    return None


def _returned(function: Function) -> list[ast.AST]:
    return [node.value for node in function.nodes if isinstance(node, (ast.Return, ast.Yield)) and node.value is not None]


def _placeholders(node: ast.AST) -> Iterator[ast.AST]:
    for one in ast.walk(node):
        if isinstance(one, ast.FormattedValue):
            yield one.value
        elif isinstance(one, ast.BinOp):
            yield from (side for side in (one.left, one.right) if isinstance(side, (ast.Name, ast.Call, ast.Attribute)))


def _may_be_words(node: ast.AST) -> bool:
    """Whether an argument may hold a sentence: never a number, a flag or a
    one-word code."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and " " in node.value.strip()
    return isinstance(node, (ast.JoinedStr, ast.BinOp, ast.Name, ast.Attribute, ast.Call, ast.IfExp, ast.BoolOp,
                             ast.Dict, ast.Subscript, ast.Await))


_PAGE_HIDDEN = re.compile(r"<(style|script|head|svg)\b.*?</\1>", re.S | re.I)
_PAGE_BLOCK = re.compile(r"</?(?:p|div|h[1-6]|li|ul|ol|td|tr|table|br|title|body|html|main|section|button|label)\b[^>]*>", re.I)


def _page_texts(source: str) -> list[str]:
    """The texts a person reads in a page or an e-mail: one per block."""
    titles = re.findall(r"<title[^>]*>(.*?)</title>", source, re.S | re.I)
    body = _PAGE_BLOCK.sub("\n\n", _PAGE_HIDDEN.sub("\n\n", source))
    parts = [re.sub(r"\s+", " ", re.sub(r"<[^>]*>", "", one)).strip() for one in [*titles, *body.split("\n\n")]]
    return list(dict.fromkeys(part for part in parts if part))


def for_people(root: Path, readers: dict, server: str = SERVER) -> tuple[dict, list[tuple[str, str]]]:
    """The sentences of each file that a person reads, and what is wrong with
    ``readers``: the list of those nobody does, each with its count,

        {file: {function or "*": [reader, count]}}

    or, for a function that holds both kinds, ``[reader, count, [hashes]]``.
    A sentence the list does not name is a person's. A file comes as a text
    with each sentence on the line it is written on, and each one's place in
    that text."""
    files: dict[str, list[Sentence]] = defaultdict(list)
    for one in read(root, server)[0]:
        if is_words(one.text):
            files[one.file].append(one)
    wrong: list[tuple[str, str]] = []
    left: dict[str, list[Sentence]] = {}
    for file, mine in files.items():
        listed = readers.get(file, {})
        kept = []
        for one in mine:
            entry = listed.get("*") or listed.get(one.function)
            if entry is None or (len(entry) > 2 and one.id.rpartition(":")[2] not in entry[2]):
                kept.append(one)
        left[file] = kept
        for name, entry in listed.items():
            count = sum(name in ("*", one.function) for one in mine) if len(entry) < 3 else \
                len({one.id.rpartition(":")[2] for one in mine if one.function == name} & set(entry[2]))
            if count != entry[1]:
                where = "this file" if name == "*" else name
                wrong.append((file, f"{where} has {count} sentences that are not a person's by the list of readers, which "
                                    f"counts {entry[1]}: say there who reads the one that changed"))
    wrong += [(file, "the list of readers names a file that sends no sentence") for file in readers
              if file not in files and not file.startswith("_")]
    return {file: _on_lines(mine) for file, mine in left.items()}, sorted(wrong)


def _on_lines(sentences: list[Sentence]) -> tuple[str, list[tuple[int, str]]]:
    """A text with each sentence on its own file's line, and where each stands."""
    source, places, line = "", [], 1
    for one in sorted(sentences, key=lambda s: s.line):
        source += "\n" * (one.line - line)
        line = one.line
        text = one.plain.replace("{x}", "Value")      # a value counts as one word
        places.append((len(source), text))
        source += text + " "
    return source, places


def read(root: Path, server: str = SERVER) -> tuple[list[Sentence], Reader]:
    reader = Reader(Program(root, server))
    return reader.sentences(), reader


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python_sentences.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("root")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--unread", action="store_true")
    args = parser.parse_args(argv)
    sentences, reader = read(Path(args.root).resolve())
    if args.json:
        for one in sentences:
            print(json.dumps({"id": one.id, **asdict(one)}, ensure_ascii=False))
        return 0
    kinds = Counter(kind for one in sentences for kind in one.kinds)
    words = sum(1 for one in sentences if is_words(one.text))
    print(f"{len(sentences)} texts, {words} of them sentences: " + ", ".join(f"{k} {kinds[k]}" for k in KINDS))
    for kind in KINDS[:-1]:
        print(f"  {kind}: " + ", ".join(f"{reader.places[kind, how]} places {how}" for how in ("read", "in part", "not")))
    unread = dict(reader.unread)
    print(f"{sum(len(v) for v in unread.values())} places unread:")
    for (why, expression), places in sorted(unread.items(), key=lambda kv: -len(kv[1])) if args.unread else []:
        print(f"  {len(places):>4}  {why}: {expression}  ({places[0][0]}:{places[0][1]})")
    for kind, key, line, expression in reader.missed if args.unread else []:
        print(f"  not read: {kind} {key}:{line} {expression}")
    for why, count in Counter(key[0] for key, places in unread.items() for _ in places).most_common():
        print(f"  {count:>4}  {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

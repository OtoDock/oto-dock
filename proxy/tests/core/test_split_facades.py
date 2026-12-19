"""What holds a module split together after its commit.

A facade keeps its old import path by re-export, and a re-export is a copy of a
binding: ``facade.name = value`` in a test makes a new attribute the moved body
never reads, and passes for the wrong reason. So a test assigns a name on a facade
only when the facade defines it, and it patches a name the facade re-exports only
when something can see the patch: the facade's own bodies, or production code that
reads the name through the facade at call time. And every piece must be able to be
the first module a process imports: a piece never imports its facade.

The patch rule sees a patch no read can reach. It cannot see a partial miss: a
patch that reaches one reader through the facade while a body that moved reads its
own binding (a clock patched on one of two modules, a shared table swapped on one).
It cannot see a name held in a variable either. The test that patches one must
patch every module whose code reads the name. The two helpers that swap a name on
every reader for the tests (``tests/_session_state.py``, ``tests/_chat_store.py``)
are held to the readers found in the tree.
"""

from __future__ import annotations

import ast
import functools
import subprocess
import symtable
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

PROXY = Path(__file__).resolve().parents[2]

FACADES = {
    "services.mcp.mcp_registry": ["services.mcp.mcp_manifest_store", "services.mcp.mcp_session_filter",
                                  "services.mcp.mcp_egress", "services.mcp.mcp_agent_skills",
                                  "services.mcp.mcp_server_resolve", "services.mcp.mcp_session_config"],
    "services.mcp.mcp_manifest_parse": ["services.mcp.mcp_manifest_blocks"],
    "services.mcp.dynamic_context": ["services.mcp.dynamic_providers"],
    "services.mcp.docker_manager": ["services.containers.compose_files"],
    "core.events.stream_pump": ["core.events.pump_rows", "core.events.turn_cards", "core.events.stored_wakes",
                                "core.events.pump_viewers", "core.events.pump_persist", "core.events.pump_queue",
                                "core.events.pump_prompts", "core.events.pump_loop"],
    "core.execution_layer": ["core.engine_records", "core.remote_engine_adapter"],
    "core.concurrency": ["core.concurrency_scan"],
    "core.remote.remote_file_flow": ["core.remote.remote_file_cache"],
    "api.media.wopi": ["api.media.wopi_bases", "api.media.wopi_access", "api.media.wopi_files"],
    "core.remote.file_sync": ["core.sync_rules", "core.remote.sync.paths", "core.remote.sync.policy",
                              "core.remote.sync.winner", "core.remote.sync.merge"],
    "core.remote.satellite_file_transfer": ["core.remote.satellite_file_verbs"],
    "core.remote.satellite_connection": ["core.remote.connection.machine_socket", "core.remote.connection.machines",
                                         "core.remote.connection.commands", "core.remote.connection.frames"],
    "core.remote.remote_workspace_sync": ["core.remote.remote_workspace_apply"],
    "core.session.session_state": [f"core.session.state.{p}" for p in ("subagents", "pump_bridge", "liveness",
                                                                         "hook_state", "engine_dirs",
                                                                         "security_codec")],
    "core.session.interactive_session": ["core.session.interactive_common", "core.session.interactive_registry",
                                         "core.session.interactive_output", "core.session.interactive_turn",
                                         "core.session.interactive_queue", "core.session.interactive_input"],
    "services.scheduler.delivery": ["services.scheduler.wake_session", "services.scheduler.wake_take"],
    "startup": ["startup_sweeps", "startup_shutdown"],
    "api.hooks.permission": ["api.hooks.questions", "api.hooks.credentials"],
    "storage.chat.db_chats": [f"storage.chat.{p}" for p in ("db_chat_lists", "db_chat_wakes", "db_chat_inputs",
                                                             "db_chat_retention", "db_media_tokens", "db_chat_plans")],
    "storage.schema": ["storage.apps.schema"],
    "ws.dashboard_warmup": ["ws.dashboard_warmup_spawn"],
    "ws.wire_events": ["ws.wire_payloads"],
    "ws.dashboard": ["ws.dashboard_photos", "ws.dashboard_chat_state", "ws.dashboard_session_rules",
                     "ws.dashboard_socket_life"],
    "core.layers.codex.layer": ["core.layers.codex.capabilities", "core.layers.codex.mcp_toml",
                                "core.layers.codex.spawn", "core.layers.codex.resume"],
    "api.agents.files": ["api.agents.file_slots", "api.agents.file_access", "api.agents.file_tree",
                         "api.agents.file_zip", "api.agents.file_io"],
    "api.mcp.mcps": ["api.mcp.mcp_controls", "api.mcp.agent_mcps"],
    "api.remote.remote_machines": ["api.remote.machines_router", "api.remote.machine_requests",
                                   "api.remote.machine_rows", "api.remote.machine_removal",
                                   "api.remote.satellite_package", "api.remote.machine_settings"],
    "api.tasks.tasks": ["api.tasks.task_access", "api.tasks.task_requests", "api.tasks.task_machine",
                        "api.tasks.task_views", "api.tasks.task_changes"],
    "auth.path_shell": ["auth.path_shell_tiers", "auth.path_shell_floor", "auth.path_shell_paths",
                        "auth.path_shell_segments", "auth.path_shell_powershell"],
    "services.community.community_agent_installer": ["services.community.template_file_seeder",
                                                     "services.community.template_task_seeder"],
    "services.community.community_installer": [
        f"services.community.{p}" for p in ("mcp_source_identity", "mcp_catalog_fetch", "mcp_folder_swap",
                                            "mcp_install_rules", "mcp_approval_effects", "mcp_request_notices")],
    "services.meetings.meeting_orchestrator": ["services.meetings.meeting_turns", "services.meetings.meeting_notes",
                                               "services.meetings.meeting_failure"],
    "services.notifications.notification_manager": [
        f"services.notifications.{p}" for p in ("notify_queues", "connections", "audience", "chat_broadcasts",
                                                "file_updates")],
    "services.engines.subscription_pool": [
        f"services.engines.{p}" for p in ("pool_state", "pool_writer", "pool_rests", "pool_bindings", "pool_tokens",
                                          "pool_select", "pool_acquire", "pool_limits", "pool_rebind", "pool_gates",
                                          "pool_env")],
    "services.apps.app_deploy": ["services.apps.app_json"],
    "services.apps.app_lint": ["services.apps.app_lint_text"],
    "api.apps.apps": ["api.apps.app_runtime"],
}


# A piece that sits in an import cycle its facade sits in too, with the module that must be
# imported before it. ``auth.path_policy`` imports ``auth.path_shell`` at its foot, so the
# command check's pieces that read the policy are imported after it, as the facade is.
FIRST_IMPORT_EXEMPT = {
    "auth.path_shell_tiers": "auth.path_policy",
    "auth.path_shell_floor": "auth.path_policy",
    "auth.path_shell_powershell": "auth.path_policy",
}


def _defined(module: str) -> set[str]:
    """What a facade's own statements bind: everything but its imports."""
    tree = ast.parse((PROXY / (module.replace(".", "/") + ".py")).read_text())
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out |= {x.id for t in targets for x in ast.walk(t) if isinstance(x, ast.Name)}
    return out


def _bound(module: str) -> set[str]:
    """What a module binds at its top: its definitions and its imports."""
    out = _defined(module)
    for node in ast.parse(_text_of(_path_of(module))).body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out |= {a.asname or a.name.split(".")[0] for a in node.names}
    return out


def _family(facade: str) -> set[str]:
    """A split's modules, found in the tree: the facade, its pieces, every module of a folder its
    pieces have to themselves, and whatever of its own package it re-exports a name from."""
    package = facade.rpartition(".")[0]
    out = {facade, *FACADES[facade]}
    for folder in {p.rpartition(".")[0] for p in FACADES[facade]} - {package}:
        out |= {f"{folder}.{f.stem}" for f in (PROXY / folder.replace(".", "/")).glob("*.py") if f.stem != "__init__"}
    read = _own_reads(facade)
    for node in ast.parse(_text_of(_path_of(facade))).body:
        if (isinstance(node, ast.ImportFrom) and (node.module or "").rpartition(".")[0] == package
                and _path_of(node.module).is_file() and any((a.asname or a.name) not in read for a in node.names)):
            out.add(node.module)
    return out


def _readers(facade: str, name: str) -> set[str]:
    """The modules of a split whose code reads its own binding of ``name``: a patch sets each."""
    return {m for m in _family(facade) if name in _bound(m) & _own_reads(m)}


def _dotted(node: ast.expr) -> str:
    """``a.b.c`` as text, "" for anything that is not a plain dotted name."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


@functools.cache
def _text_of(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _path_of(module: str) -> Path:
    return PROXY / (module.replace(".", "/") + ".py")


@functools.cache
def _index_of(path: Path) -> SimpleNamespace:
    """One walk of a file, for every question the tests below ask of it."""
    tree = ast.parse(_text_of(path))
    top = {id(node) for node in tree.body}
    index = SimpleNamespace(imports=[], lazy_from=[], patches=[], reads=set(), stores=[])
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            index.imports.append(node)
            if isinstance(node, ast.ImportFrom) and id(node) not in top:
                index.lazy_from.append(node)
        elif isinstance(node, ast.Call):
            word = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if word in {"setattr", "delattr", "patch", "object"} and node.args:
                index.patches.append(node)
        elif isinstance(node, ast.Attribute):
            head = _dotted(node.value)
            if head:
                index.reads.add((head, node.attr))
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    index.stores.append((head, node.attr, node.lineno))
    return index


def _aliases(path: Path, module: str) -> set[str]:
    head, _, leaf = module.rpartition(".")
    out: set[str] = set()
    for node in _index_of(path).imports:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == module and (a.asname or "." not in module):
                    out.add(a.asname or module)
        elif head and node.module == head:
            out |= {a.asname or a.name for a in node.names if a.name == leaf}
    return out


@functools.cache
def _production_files() -> tuple[Path, ...]:
    return tuple(p for p in PROXY.rglob("*.py")
                 if not {"venv", "tests", "__pycache__"} & set(p.relative_to(PROXY).parts))


@functools.cache
def _test_files() -> tuple[Path, ...]:
    return tuple(sorted((PROXY / "tests").rglob("*.py")))


def _own_reads(module: str) -> set[str]:
    """The names a facade's own statements read, at any depth."""
    path = PROXY / (module.replace(".", "/") + ".py")
    names: set[str] = set()

    def walk(table: symtable.SymbolTable) -> None:
        for symbol in table.get_symbols():
            module_level = table.get_type() == "module"
            if symbol.is_referenced() and (module_level or symbol.is_global()):
                names.add(symbol.get_name())
        for child in table.get_children():
            walk(child)

    walk(symtable.symtable(_text_of(path), str(path), "exec"))
    return names


def _call_time_readers(module: str) -> set[str]:
    """The names production code reads through the facade when it runs: an
    attribute of the module, or a ``from`` import inside a function. A ``from``
    import at a module's top holds what it first found and never sees a patch."""
    leaf = module.rsplit(".", 1)[-1]
    own_file = PROXY / (module.replace(".", "/") + ".py")
    names: set[str] = set()
    for path in _production_files():
        if path == own_file or leaf not in _text_of(path):
            continue
        index = _index_of(path)
        heads = _aliases(path, module) | {module}
        names |= {name for head, name in index.reads if head in heads}
        for node in index.lazy_from:
            if node.module == module:
                names |= {a.name for a in node.names}
    return names


def _patched_names(path: Path, module: str) -> list[tuple[str, int]]:
    """Every (name, line) a test patches on the module in a form that names it:
    ``setattr``, ``patch.object``, ``delattr``, or a dotted string."""
    aliases = _aliases(path, module)
    out: list[tuple[str, int]] = []
    for node in _index_of(path).patches:
        first = node.args[0]
        if (isinstance(first, ast.Name) and first.id in aliases and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)):
            out.append((node.args[1].value, node.lineno))
        elif (isinstance(first, ast.Constant) and isinstance(first.value, str)
                and first.value.startswith(module + ".")):
            out.append((first.value[len(module) + 1:].split(".")[0], node.lineno))
    return out


def test_every_patch_of_a_re_exported_name_has_a_reader():
    """A patch of a name the facade only re-exports reaches nothing unless the
    facade's own bodies read it or production reads it through the facade."""
    unread: dict[str, list[str]] = defaultdict(list)
    for module in FACADES:
        leaf = module.rsplit(".", 1)[-1]
        seen = _defined(module) | _own_reads(module) | _call_time_readers(module)
        for path in _test_files():
            if leaf not in _text_of(path):
                continue
            for name, line in _patched_names(path, module):
                if name not in seen:
                    unread[module].append(f"{path.relative_to(PROXY)}:{line} {name}")
    assert dict(unread) == {}, "patch the module whose code reads the name"


def test_no_test_assigns_a_name_a_facade_only_re_exports():
    wrong: list[str] = []
    for module in FACADES:
        leaf = module.rsplit(".", 1)[-1]
        own = _defined(module)
        for path in _test_files():
            if leaf not in _text_of(path):
                continue
            names = _aliases(path, module)
            for head, attr, line in _index_of(path).stores:
                if head in names and attr not in own:
                    wrong.append(f"{path.relative_to(PROXY)}:{line} {head}.{attr}")
    assert wrong == []


def test_the_helpers_swap_a_name_on_every_reader():
    """A reader a later split adds is missed without a sound: the swap reaches one of two."""
    from tests import _chat_store, _session_state
    swapped = {("core.session.session_state", name): modules for name, modules in _session_state.READERS.items()}
    swapped["storage.chat.db_chats", "get_conn"] = _chat_store.CHAT_STORE
    missed = {f"{facade} {name}": sorted(_readers(facade, name) - {m.__name__ for m in modules})
              for (facade, name), modules in swapped.items()}
    assert {k: v for k, v in missed.items() if v} == {}, "the helper's list lacks a module that reads the name"


@pytest.mark.parametrize("facade", sorted(FACADES))
def test_a_piece_never_imports_its_facade(facade):
    for piece in FACADES[facade]:
        tree = ast.parse((PROXY / (piece.replace(".", "/") + ".py")).read_text())
        checking = {id(x) for n in tree.body
                    if isinstance(n, ast.If) and ast.unparse(n.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
                    for s in n.body for x in ast.walk(s)}
        for node in ast.walk(tree):
            if id(node) in checking:
                continue
            if isinstance(node, ast.Import):
                assert facade not in {a.name for a in node.names}, piece
            elif isinstance(node, ast.ImportFrom):
                assert node.module != facade, piece
                head, _, leaf = facade.rpartition(".")
                assert not (head and node.module == head and leaf in {a.name for a in node.names}), piece


def test_every_piece_imports_first():
    """Each piece alone in a fresh interpreter; a piece in a cycle right after the module the
    cycle needs first."""
    pieces = sorted(p for ps in FACADES.values() for p in ps)

    def first_import(module: str) -> str:
        before = FIRST_IMPORT_EXEMPT.get(module)
        code = f"import {before}, {module}" if before else f"import {module}"
        out = subprocess.run([sys.executable, "-c", code], cwd=str(PROXY),
                             capture_output=True, text=True, timeout=180)
        if out.returncode == 0:
            return ""
        return f"{module}: {(out.stderr.strip().splitlines() or ['?'])[-1]}"

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert [f for f in pool.map(first_import, pieces) if f] == []


def test_every_exemption_is_a_listed_piece():
    """An exemption names a piece of a facade, so a stale one cannot hide a new piece."""
    pieces = {p for ps in FACADES.values() for p in ps}
    assert set(FIRST_IMPORT_EXEMPT) <= pieces

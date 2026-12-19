"""One writer of a ``file_push`` frame on this machine: only
``satellite/transport/pushed_files.py`` writes or removes a file a frame
names. Read from the syntax tree: the frame's handler and the modules that
judge it call no call that writes, and the handler reaches the disk through
the writer alone, beside the hook re-apply (``_reapply_hooks_after_push``),
which rewrites a live session's own hook settings after the writer's end.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: The calls that write, make or remove beneath a root (``host/safe_fs``), and
#: the raw ones beside them.
SAFE_FS_WRITES = frozenset({
    "atomic_write_beneath", "open_append_beneath", "commit_partial", "unlink_beneath",
    "rename_beneath", "mkdirs_beneath", "rmdir_beneath", "rmtree_beneath",
    "sweep_temps_beneath", "sweep_temps_in",
})
RAW_WRITES = frozenset({
    "os.replace", "os.rename", "os.renames", "os.unlink", "os.remove", "os.makedirs", "os.mkdir",
    "os.rmdir", "os.removedirs", "os.truncate", "os.link", "os.symlink", "os.write",
    "shutil.rmtree", "shutil.move", "shutil.copy", "shutil.copy2", "shutil.copyfile",
})
#: The flags with which ``os.open`` opens to write, make or cut a file.
WRITE_FLAGS = frozenset({"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC", "O_EXCL"})
PATH_WRITES = frozenset({"write_bytes", "write_text", "unlink", "mkdir", "rmdir", "rename", "replace",
                         "touch", "symlink_to", "hardlink_to"})


def _tree(rel: str) -> ast.Module:
    return ast.parse((ROOT / rel).read_text(encoding="utf-8"))


def _functions(tree: ast.Module) -> dict[str, ast.AST]:
    found: dict[str, ast.AST] = {}

    def walk(node, chain):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = ".".join((*chain, child.name))
                found[name] = child
                walk(child, (*chain, child.name))
            elif isinstance(child, ast.ClassDef):
                walk(child, (*chain, child.name))
    walk(tree, ())
    return found


def _argument(node: ast.Call, at: int, name: str) -> ast.AST | None:
    return node.args[at] if len(node.args) > at else next((k.value for k in node.keywords if k.arg == name), None)


def _writing_mode(mode: ast.AST | None) -> bool:
    """A mode given as text that writes, appends, makes or updates."""
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and bool(set(mode.value) & set("wax+"))


def _writing_flags(flags: ast.AST | None) -> bool:
    """``os.open`` flags that name a way to write."""
    names = {n.attr if isinstance(n, ast.Attribute) else n.id
             for n in ast.walk(flags) if isinstance(n, (ast.Attribute, ast.Name))} if flags is not None else set()
    return bool(names & WRITE_FLAGS)


def _writes(fn: ast.AST) -> list[str]:
    """The calls in ``fn``'s body that write, make or remove."""
    out = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("open", "fdopen"):
            dotted = ast.unparse(func)
            if dotted == "os.open":
                writes = _writing_flags(_argument(node, 1, "flags"))
            elif dotted == "os.fdopen":
                writes = _writing_mode(_argument(node, 1, "mode"))
            else:
                # ``Path.open`` and its kin take the mode first.
                writes = func.attr == "open" and _writing_mode(_argument(node, 0, "mode"))
            if writes:
                out.append(dotted)
        elif isinstance(func, ast.Attribute):
            dotted = ast.unparse(func)
            # ``str.replace`` takes two arguments, ``Path.replace`` one.
            path_call = func.attr in PATH_WRITES and not (func.attr == "replace" and len(node.args) >= 2)
            if func.attr in SAFE_FS_WRITES or dotted in RAW_WRITES or path_call:
                out.append(dotted)
        elif isinstance(func, ast.Name) and func.id == "open":
            mode = node.args[1] if len(node.args) > 1 else next(
                (k.value for k in node.keywords if k.arg == "mode"), None)
            if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & set("wax+"):
                out.append("open")
        elif isinstance(func, ast.Name) and func.id in SAFE_FS_WRITES:
            out.append(func.id)
    return out


@pytest.mark.parametrize("call", [
    'path.open("w")', 'path.open(mode="ab")', 'os.open(name, os.O_WRONLY | os.O_CREAT)',
    'os.open(name, flags=O_RDWR)', 'os.write(fd, data)', 'os.fdopen(fd, "wb")', 'os.fdopen(fd, mode="a")',
    'open(name, "x")'])
def test_the_net_catches_every_way_to_write(call):
    assert _writes(ast.parse(f"def f():\n    {call}\n").body[0]) != [], call


@pytest.mark.parametrize("call", [
    "path.open()", 'path.open("rb")', "os.open(name, os.O_RDONLY | os.O_NOFOLLOW)", "os.fdopen(fd)",
    'os.fdopen(fd, "rb")', "os.read(fd, 1)", "open(name)"])
def test_the_net_lets_a_read_through(call):
    assert _writes(ast.parse(f"def f():\n    {call}\n").body[0]) == [], call


PUSH_ROAD = ("FileChannelMixin.file_push", "FileChannelMixin.queue_push", "FileChannelMixin._refuse_push",
             "FileChannelMixin._push_outcome", "FileChannelMixin._judge_push",
             "FileChannelMixin.file_push_cancel", "FileChannelMixin._answer_cancel",
             "FileChannelMixin.drop_pushes", "FileChannelMixin._writer", "FileChannelMixin._baselines_of")


def _own_calls(fn: ast.AST) -> list[str]:
    return sorted({node.func.attr for node in ast.walk(fn) if isinstance(node, ast.Call)
                   and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                   and node.func.value.id == "self"})


def test_the_frames_handler_writes_nothing_itself():
    fns = _functions(_tree("sessions/file_channel.py"))
    assert {name: _writes(fns[name]) for name in PUSH_ROAD} == {name: [] for name in PUSH_ROAD}


def test_the_handler_reaches_the_disk_through_the_writer_and_the_hook_re_apply_alone():
    """The frame is judged and handed to the writer in ``queue_push``; the wait
    for its outcome re-applies a live session's hooks after the writer's end."""
    fns = _functions(_tree("sessions/file_channel.py"))
    assert _own_calls(fns["FileChannelMixin.file_push"]) == ["queue_push"]
    queue = fns["FileChannelMixin.queue_push"]
    assert _own_calls(queue) == ["_judge_push", "_push_outcome", "_refuse_push", "_writer"]
    handed = [ast.unparse(node.func) for node in ast.walk(queue) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Attribute) and node.func.attr == "submit"]
    assert handed == ["self._writer().submit"]
    assert _own_calls(fns["FileChannelMixin._push_outcome"]) == ["_reapply_hooks_after_push"]
    hooks = fns["FileChannelMixin._reapply_hooks_after_push"]
    assert {n.func.id for n in ast.walk(hooks) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id.startswith("rewrite_")} == {"rewrite_cli_hooks", "rewrite_codex_hooks"}


def test_no_module_on_the_road_writes_but_the_writer():
    """The judges and the sync's own module write nothing a frame names; the
    one call left in ``file_sync`` that removes is the prune the writer runs
    under its shape lock (and an older Path form nothing calls)."""
    for rel in ("sessions/host_paths.py", "host/auth_paths.py"):
        fns = _functions(_tree(rel))
        assert {n: w for n, f in fns.items() if (w := _writes(f)) and n != "unpack_tarball"} == {}, rel
    fns = _functions(_tree("transport/file_sync.py"))
    writers = {n for n, f in fns.items() if _writes(f)}
    assert writers == {"_prune_empty_parents_beneath", "prune_empty_parents"}
    calls = [n for n, f in _functions(_tree("transport/pushed_files.py")).items() if _writes(f)]
    assert {"Pushes._whole", "Pushes._chunk", "Pushes._delete"} <= set(calls)

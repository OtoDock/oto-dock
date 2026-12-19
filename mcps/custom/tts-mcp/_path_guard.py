"""Where a media tool saves a file it made: always under the workspace the
platform hands it through the manifest's ``path_env`` (the ``workspace`` role).

A tool calls ``save_path(root, save_path, ext=..., prefix=...)`` with its own
root variable's value, or ``save_paths(root, save_path, count, ...)`` for the
files one call makes:

- nothing given: ``<root>/generated-assets/<prefix>_<8 hex>.<ext>``
- a bare file name: that name in ``<root>/generated-assets/``, even when the
  workspace holds a folder of that name
- a relative path with a folder: joined under the root
- an absolute path under the root: kept
- an absolute path elsewhere, or a relative one that climbs out with ``..``:
  its file name in ``<root>/generated-assets/``
- a folder (a path ending in ``/``, or one that names an existing folder): a
  made-up file name in it, and the workspace itself counts as nothing given
- several files: a made-up name each in a folder or when nothing is given, and
  a file's own name numbered (``cat_1.png``, ``cat_2.png``)

The folder the answer names is created. ``save_refusal(root)`` is asked before
a paid call: a session that cannot write the workspace makes nothing, and the
tool answers with the refusal as it is, an error answer the platform charges
nothing for.

The guard is a courtesy, never the boundary: the platform judges a declared
path argument before the tool sees it (the stdio interceptor on a paired
computer, the sandbox's mounts on the platform).

Every media MCP that uses it carries a byte copy named ``_path_guard.py`` (an
MCP imports nothing outside its own folder): edit this file, then copy it.
"""

import os
import uuid

DEFAULT_SUBDIR = "generated-assets"
SAVE_REFUSED = "This session cannot save files here, so nothing was made."


def save_path(root: str, save_path: str | None, *, ext: str, prefix: str, root_name: str,
              default_dir: str = DEFAULT_SUBDIR) -> str:
    """The absolute path the tool writes its file to, its folder created.
    ``root_name`` names the root's variable in the error a missing root
    raises (``RuntimeError``)."""
    return save_paths(root, save_path, 1, ext=ext, prefix=prefix, root_name=root_name,
                      default_dir=default_dir)[0]


def save_paths(root: str, save_path: str | None, count: int, *, ext: str, prefix: str, root_name: str,
               default_dir: str = DEFAULT_SUBDIR) -> list[str]:
    """The absolute paths of the ``count`` files one call makes, their folder
    created: in a folder, or with nothing given, a made-up name each, and a
    file's own name numbered when there are more than one."""
    if not root:
        raise RuntimeError(
            f"{root_name} is not set. The tool's manifest must declare "
            f"`path_env: {{\"{root_name}\": {{\"role\": \"workspace\"}}}}` and the platform must inject it."
        )
    place, is_folder = _place(root.rstrip("/"), save_path, default_dir)
    if is_folder:
        return [os.path.join(place, f"{prefix}_{uuid.uuid4().hex[:8]}.{ext}") for _ in range(count)]
    if count == 1:
        return [place]
    stem, suffix = os.path.splitext(place)
    return [f"{stem}_{n}{suffix}" for n in range(1, count + 1)]


def _place(workspace: str, save_path: str | None, default_dir: str) -> tuple[str, bool]:
    """Where a save lands, created: ``(folder, True)`` when a made-up name goes
    in that folder, ``(path, False)`` for a file's own name."""
    folder = os.path.join(workspace, default_dir)

    def _in_folder(name: str) -> tuple[str, bool]:
        os.makedirs(folder, exist_ok=True)
        # A name of dots alone is no file's name: the folder itself or its parent.
        if not name.strip("."):
            return folder, True
        path = os.path.join(folder, name)
        return path, os.path.isdir(path)

    def _under_root(path: str) -> tuple[str, bool]:
        # The workspace itself is no file's name, and a folder gets a file in it.
        if path == workspace:
            return _in_folder("")
        if save_path.endswith(("/", os.sep)) or os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
            return path, True
        os.makedirs(os.path.dirname(path) or workspace, exist_ok=True)
        return path, False

    if not save_path:
        return _in_folder("")
    normalized = os.path.normpath(save_path)
    if os.path.isabs(save_path):
        if normalized == workspace or normalized.startswith(workspace + os.sep):
            return _under_root(normalized)
        return _in_folder(os.path.basename(normalized))
    if normalized.startswith(".." + os.sep) or normalized == "..":
        return _in_folder(os.path.basename(normalized))
    if os.sep not in normalized and "/" not in save_path:
        return _in_folder(normalized)
    return _under_root(os.path.normpath(os.path.join(workspace, normalized)))


def save_refusal(root: str) -> str | None:
    """The tool's answer when the workspace every save lands under takes no
    write (read only, or not there), else None: the vendor is never paid for
    a file that cannot be kept. It starts with ``Error``, so the platform reads
    the call as failed and no cost row charges it. An unset root is
    ``save_path``'s own error."""
    if root and not os.access(root, os.W_OK):
        return f"Error: {SAVE_REFUSED}"
    return None

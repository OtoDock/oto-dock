"""The files a Codex ``apply_patch`` names, read as Codex's own parser reads
them (``codex-rs/apply-patch/src/streaming_parser.rs``, compared at each
bump of the pin): the permission gate judges each one, so a
header Codex takes is never missed and a line it takes for text is no file.
And the patch a shell line hands to Codex's own ``apply_patch``
(``shell_patch``), so the person's Allow of that line answers the patch.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

_FILE_KINDS = ("Add File", "Update File", "Delete File")
_MOVE = "Move to"
_MARKERS = tuple((kind, f"*** {kind}: ") for kind in (*_FILE_KINDS, _MOVE))
# The shape of a header, whatever its kind.
_HEADER_RE = re.compile(r"\*\*\* [^:]+:")
# A shell line Codex applies as a patch itself before any shell runs: one
# ``apply_patch`` behind at most one plain ``cd``, on a here-document under a
# single-quoted plain delimiter, nothing after. The permission gate's
# ``_PATCH_HEAD`` and ``_a_patch``, held equal by a test.
_SHELL_PATCH_HEAD = re.compile(
    r"(?:cd [A-Za-z0-9_./][A-Za-z0-9_./-]* && )?(?:apply_patch|applypatch) <<'([A-Za-z0-9_]+)'")


def patch_files(tool_input: dict | str) -> list[tuple[str, str, tuple[bool, ...]]]:
    """``(kind, path, checks)`` for every file a Codex ``apply_patch`` names.

    ``Update File`` reads the original before writing it back (a zero-chunk
    update with ``Move to`` copies the file verbatim), so it needs the read
    AND the write check; ``Add File`` / ``Delete File`` / ``Move to`` are
    writes.

    Codex reads a header without the white space around its line, so a path
    keeps what stands before it and loses what stands after. Inside an
    update a line that begins with a space is a context line, whatever it
    says.
    """
    return [(kind, raw, (False, True) if kind == "Update File" else (True,))
            for kind, raw in _headers(tool_input) if kind]


def shell_patch(line: str) -> str | None:
    """The patch a shell line hands to Codex's own ``apply_patch`` (its
    here-document's body, which Codex 0.177 also passes to the PreToolUse
    hook as an ``apply_patch`` call of its own), None for any other line."""
    head, nl, rest = line.partition("\n")
    m = _SHELL_PATCH_HEAD.fullmatch(head)
    if not m or not nl:
        return None
    lines = (rest[:-1] if rest.endswith("\n") else rest).split("\n")
    if lines[-1] != m.group(1) or m.group(1) in lines[:-1]:
        return None
    return "\n".join(lines[:-1])


def unknown_header(tool_input: dict | str) -> str:
    """The first line of a patch with a header's shape and a kind this reader
    does not know, or "": a file is judged by the headers it knows alone."""
    return next((raw for kind, raw in _headers(tool_input) if not kind), "")


def _headers(tool_input: dict | str) -> Iterator[tuple[str, str]]:
    """``(kind, path)`` of every header, in order; ``("", line)`` for one of
    an unknown kind."""
    text: object = tool_input
    if isinstance(tool_input, dict):
        text = (
            tool_input.get("command") or tool_input.get("patch")
            or tool_input.get("input") or tool_input.get("patch_text") or ""
        )
    if not isinstance(text, str):
        return
    updating = False
    for line in text.split("\n"):
        if updating and line.startswith(" "):
            continue
        header = line.strip()
        kind, raw = next(((kind, header[len(marker):]) for kind, marker in _MARKERS if header.startswith(marker)),
                         ("", header))
        if kind:
            updating = kind == "Update File" or (updating and kind == _MOVE)
        elif not _HEADER_RE.match(header):
            continue
        yield kind, raw

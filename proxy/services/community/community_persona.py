"""A community agent's persona in two parts: what a manager reads of it, and
how an agent from before them moves to them.

The community's part is the agent's newest row of
``storage/agents/db_personas.py``: a text of the catalog's template, read
first in the prompt and written by nothing a session reaches. The managers'
part is ``config/agent.md``, the file the agent and its managers write, read
after it. An update replaces the community's part and never writes
``agent.md``, except at the first update of an agent whose persona is still
one part: ``managers_part`` then takes the community's text out of the file,
committed to the config history first.
"""

from __future__ import annotations

import asyncio
import dataclasses
import difflib
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import config
from core import agent_folder, layout, placement
from services.infra import path_confinement, safe_fs
from storage.agents import db_personas

logger = logging.getLogger("otodock.community-persona")

OWN_FILE = "agent.md"
#: The most of a persona text read whole, as the prompt reads it.
TEXT_MAX_BYTES = 5 * 1024 * 1024
#: The longest difference shown, in lines; the rest is named as cut.
DIFF_MAX_LINES = 400
#: The commits of ``agent.md``'s own log the move reads for the installed text.
HISTORY_COMMITS = 200

PARTS_TWO, PARTS_WHOLE, PARTS_NONE = "two", "whole", "none"

#: What the agent reads between the community's part and its own (text an
#: agent reads, never a person).
OWN_HEADING = ("# This agent's own instructions\n\n"
               "The managers of this agent wrote these. Where they differ from the instructions above, "
               "follow these.")

#: An update's note when ``agent.md`` changed while the update ran.
OWN_NOT_WRITTEN = "Your own instructions could not be written, so the community's text was left in them."
OWN_CHANGED_DURING = "Your own instructions changed during the update, so the community's text was left in them."
NOT_KEPT = "That text is not kept for this agent."
OWN_NOT_PLAIN = "agent.md is not a plain text file, so the persona was not changed."
HISTORY_NOT_SAVED = "The persona's history could not be saved, so your own instructions were not changed."
NO_PERSONA = "The new version has no persona text, so the persona was not changed."
#: The config history's subject for agent.md as it was before the move wrote
#: it: the upgrade guide's rollback names the commit by it.
KEPT_COMMIT = "The persona before the platform replaced it"


class PersonaError(ValueError):
    """A refusal a person reads, in one sentence."""


class HistoryNotSaved(PersonaError):
    """The text a write would replace did not land in the config history."""


#: Why a session does not start when its persona's parts cannot be read.
PERSONA_UNREADABLE = "This agent's persona could not be read, so this cannot run now. Try again in a few minutes."


class PersonaUnreadable(placement.PlacementRefused):
    """A session refused because the agents cache or the persona table could
    not answer: no chat, task, wake or call runs with half a persona or with
    none. Of the family every door shows as a refused start, its sentence
    the person's."""

    def __init__(self) -> None:
        super().__init__(PERSONA_UNREADABLE)


@dataclasses.dataclass(frozen=True)
class OwnFile:
    """``config/agent.md`` as it is: its text, or None with ``plain`` False
    when it is there but not a plain text file within the cap, or None with
    ``plain`` True when it is missing."""
    text: str | None
    plain: bool


def own_path(agent: str) -> Path:
    return config.get_agent_dir(agent) / layout.CONFIG / OWN_FILE


def read_own(agent: str) -> OwnFile:
    """``config/agent.md`` read beneath the agent's real folder with no link
    followed, at most ``TEXT_MAX_BYTES``."""
    path = own_path(agent)
    try:
        data = safe_fs.read_bytes_beneath(*agent_folder.beneath_agent(path, agent), max_size=TEXT_MAX_BYTES)
    except FileNotFoundError:
        return OwnFile(None, True)
    except OSError:
        return OwnFile(None, False)
    try:
        return OwnFile(data.decode("utf-8"), True)
    except UnicodeDecodeError:
        return OwnFile(None, False)


def split_head(own: str, heads: Sequence[str]) -> str | None:
    """How the prompt reads a copy of a community text at the head of
    ``agent.md``: the text after the copy, or None when there is none.

    ``heads`` are the community's part and the earlier community texts the
    agent keeps, newest first. A copy is the file's text, leading whitespace
    aside, beginning with a head's text, trailing whitespace aside, and
    ending there: at the end of the file, or at a line break after spaces or
    tabs. Words added to a copy's last line make no copy. An empty head is no
    head. The longest head that matches wins: a newer text may be an older
    one without its last section, and that section is no own line."""
    text = own.lstrip()
    for head in sorted(heads, key=lambda h: len(h.strip()), reverse=True):
        core = head.strip()
        if not core or not text.startswith(core):
            continue
        rest = text[len(core):]
        after = rest.lstrip(" \t")
        if not after or after.startswith(("\n", "\r\n")):
            return after
    return None


#: A heading line, one item of its own.
_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")
#: The first line of a list item.
_LIST_ITEM = re.compile(r"[ \t]*(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")


def _lines(text: str) -> list[str]:
    """``text``'s lines without their endings (a carriage return before the
    newline is part of the ending), its first without a byte order mark."""
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    lines = [line[:-1] if line.endswith("\r") else line for line in lines]
    if lines and lines[0].startswith("﻿"):
        lines[0] = lines[0][1:]
    return lines


def _items(lines: Sequence[str]) -> list[tuple[int, int]]:
    """The items of a persona text, in order, as ``(first, last)`` line
    indexes: a heading line; a list item, its first line and the lines that
    continue it; a paragraph. Blank lines part them and belong to none."""
    items: list[tuple[int, int]] = []
    open_item = False
    for i, line in enumerate(lines):
        if not line.strip():
            open_item = False
        elif _HEADING.match(line):
            items.append((i, i))
            open_item = False
        elif open_item and not _LIST_ITEM.match(line):
            items[-1] = (items[-1][0], i)
        else:
            items.append((i, i))
            open_item = True
    return items


def managers_part(agent_md: str, community: Sequence[str]) -> str | None:
    """The move's one rule: ``agent_md`` without every heading, paragraph
    and list item that one of the ``community`` texts also holds, word for
    word; every other item stays whole and in its order, with the blank
    lines that stood before it (none before the first), and one blank line
    where an item that left stood between two that stay with none, so the
    two stay apart. None when no item leaves, so nothing is written. Pure:
    no file, no database, no model."""
    known: set[tuple[str, ...]] = set()
    for text in community:
        lines = _lines(text)
        known.update(tuple(lines[a:b + 1]) for a, b in _items(lines))
    lines = _lines(agent_md)
    items = _items(lines)
    kept = [i for i, (a, b) in enumerate(items) if tuple(lines[a:b + 1]) not in known]
    if len(kept) == len(items):
        return None
    out: list[str] = []
    for n, i in enumerate(kept):
        a, b = items[i]
        if n:
            blank = a
            while blank > 0 and not lines[blank - 1].strip():
                blank -= 1
            out.extend(lines[blank:a])
            if blank == a and kept[n - 1] != i - 1:
                out.append("")
        out.extend(lines[a:b + 1])
    return "\n".join(out) + "\n" if out else ""


def compose(heads: Sequence[str], own: str) -> str:
    """The persona section of the prompt. With no community text (``heads``
    empty), ``own`` as it is. Else the community's part (``heads[0]``), then,
    when ``agent.md`` holds text of its own beyond a copy at its head, a
    heading and that text, which wins."""
    if not heads:
        return own
    community = heads[0]
    rest = split_head(own, heads)
    own_part = rest if rest is not None else own
    if not own_part.strip():
        return community
    return f"{community.rstrip()}\n\n---\n\n{OWN_HEADING}\n\n{own_part.strip()}\n"


def prompt_heads(agent: str) -> list[str]:
    """The community texts a prompt reads for ``agent``, newest first: none
    for an agent with no row, a person's own or a local folder's, with no
    read of the table. Raises when the agents cache or the table cannot
    answer: the caller then builds no prompt, never half a persona."""
    from storage.agents import agent_store
    if not is_catalog_agent(agent_store.get_agent(agent)):
        return []
    return db_personas.community_texts(agent)


def parts_word(agent: str) -> str:
    """``OTO_PERSONA_PARTS`` for a session of ``agent``: ``"two"`` when its
    persona has two parts, else empty, the words of a whole persona, which
    are the safe ones (a whole agent told to send its own part would replace
    its persona with it). Reads the table for an agent from the catalog only.
    Synchronous: call it off the event loop."""
    from storage.agents import agent_store
    try:
        if not is_catalog_agent(agent_store.get_agent(agent)):
            return ""
        return PARTS_TWO if db_personas.has_community_part(agent) else ""
    except Exception:  # noqa: BLE001  # a word that only narrows what a tool says, never a refusal
        logger.warning("persona of %s: whether it has two parts was not read", agent, exc_info=True)
        return ""


#: Where an agent's template came from, as ``template_origin`` names it.
SOURCE_COMMUNITY, SOURCE_LOCAL = "community", "local"
_LOCAL_MARK = "local:"


def template_origin(row: dict | None) -> dict[str, str]:
    """The template an agent was made from, as its row recorded it at the
    install: ``{"slug", "source"}``. ``source`` is ``community`` for the
    catalog's template (the column holds its slug) and ``local`` for a
    local folder's (``local:<slug>``, so it never passes for the catalog
    entry that shares its name); both are empty for an agent made by hand.
    No other column is read, so a rename changes nothing."""
    ref = str((row or {}).get("community_template") or "")
    if ref.startswith(_LOCAL_MARK):
        return {"slug": ref[len(_LOCAL_MARK):], "source": SOURCE_LOCAL}
    if ref:
        return {"slug": ref, "source": SOURCE_COMMUNITY}
    return {"slug": "", "source": ""}


def is_catalog_agent(row: dict | None) -> bool:
    """An agent installed from the catalog (a local folder's template is not)."""
    return template_origin(row)["source"] == SOURCE_COMMUNITY


#: Unchanged lines shown around each change of a difference.
DIFF_CONTEXT = 2


def persona_diff(before: str, after: str) -> list[dict]:
    """The difference of two texts as a person reads it, no programmer's
    marks: chunks ``{"kind": "same" | "removed" | "added", "lines": [...]}``
    in order, ``DIFF_CONTEXT`` unchanged lines around each change, a
    ``"gap"`` chunk between changes far apart, at most ``DIFF_MAX_LINES``
    lines and then a ``"more"`` chunk with the ``count`` of lines left out.
    Empty when the texts are the same."""
    a, b = before.splitlines(), after.splitlines()
    chunks: list[dict] = []
    shown = left = 0

    def add(kind: str, lines: list[str]) -> None:
        nonlocal shown, left
        room = max(0, DIFF_MAX_LINES - shown)
        if lines and room:
            chunks.append({"kind": kind, "lines": lines[:room]})
        shown += min(len(lines), room)
        left += len(lines) - min(len(lines), room)

    groups = difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(DIFF_CONTEXT)
    for i, group in enumerate(groups):
        if i and shown < DIFF_MAX_LINES:
            chunks.append({"kind": "gap", "lines": []})
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                add("same", a[i1:i2])
            if tag in ("replace", "delete"):
                add("removed", a[i1:i2])
            if tag in ("replace", "insert"):
                add("added", b[j1:j2])
    if left:
        chunks.append({"kind": "more", "lines": [], "count": left})
    return chunks


def view(agent: str) -> dict:
    """What a manager reads of the agent's persona (``GET .../persona``)."""
    from storage.agents import agent_store
    row = agent_store.get_agent(agent) or {}
    part = db_personas.current(agent)
    if part is not None:
        parts = PARTS_TWO
        version = str(part["version"])
    elif is_catalog_agent(row):
        parts = PARTS_WHOLE
        version = str(row.get("community_template_version") or "")
    else:
        parts = PARTS_NONE
        version = ""
    return {
        "parts": parts,
        "community": part["text"] if part is not None else None,
        "version": version,
        "kept": [_kept_entry(r) for r in db_personas.kept(agent)],
        # The weekly update takes a new version of this agent by itself.
        "weekly": bool(row.get("weekly_persona_update", True)),
    }


def _kept_entry(row: dict) -> dict:
    at = row.get("at")
    return {"id": int(row["id"]), "version": row["version"], "why": row["why"],
            "by": row["by_sub"], "at": at.isoformat() if at is not None else ""}


def kept_text(agent: str, row_id: int) -> dict:
    """One earlier community text and its difference with the text that
    came after it."""
    row = db_personas.kept_text(agent, row_id)
    if row is None or int(row["id"]) == int((db_personas.current(agent) or {}).get("id") or -1):
        raise PersonaError(NOT_KEPT)
    after = db_personas.next_text(agent, int(row["id"]))
    return {**_kept_entry(row), "text": row["text"],
            "diff": persona_diff(row["text"], after) if after is not None else []}


def _commit_own(agent: str, message: str) -> bytes | None:
    """``agent.md`` as it is, committed to the config history; the bytes the
    commit holds, None when it did not land."""
    from services.infra import git_writer
    path = own_path(agent)
    sha = git_writer.commit_paths(path.parent, [path], message)
    return git_writer.file_at(path.parent, sha, OWN_FILE) if sha else None


def keep_in_history(agent: str, own: OwnFile) -> None:
    """``agent.md`` as it is, committed to the config history before the
    move writes it. ``HistoryNotSaved`` unless the commit holds exactly its
    bytes."""
    if _commit_own(agent, KEPT_COMMIT) != (own.text or "").encode("utf-8"):
        logger.warning("persona of %s: agent.md before the move did not land in its history", agent)
        raise HistoryNotSaved(HISTORY_NOT_SAVED)


def write_own(agent: str, text: str) -> None:
    """``config/agent.md`` written whole beneath the agent's real folder, a
    link at the name replaced and never written through, then committed to
    the config history."""
    path = own_path(agent)
    safe_fs.atomic_write_beneath(*agent_folder.beneath_agent(path, agent), text.encode("utf-8"),
                                 mkdirs=True, fsync=False)
    try:
        _commit_own(agent, "The persona as the platform wrote it")
    except Exception:  # noqa: BLE001  # the file is written; the history holds the file before it
        logger.warning("persona of %s: agent.md as written did not land in its history", agent, exc_info=True)


async def _publish_own(agent: str) -> None:
    """A platform write of ``agent.md`` reaches the agent's paired computers
    like any config write, the platform its author."""
    from services.infra import file_bookkeeping
    path = own_path(agent)
    rel = path.relative_to(config.get_agent_dir(agent)).as_posix()
    try:
        await file_bookkeeping.push_file_write(agent, rel, path, writer=None)
    except Exception:  # noqa: BLE001  # the file is written; a paired computer takes it at its next sync
        logger.warning("persona of %s: the write of agent.md was not published", agent, exc_info=True)


# ── the text an agent was installed from ────────────────────────────────────


def _from_own_file(run, own: OwnFile) -> Iterator[str]:
    if own.text is not None:
        yield own.text


def _from_new_version(run, own: OwnFile) -> Iterator[str]:
    yield run.new.prompt_md


def _from_history(run, own: OwnFile) -> Iterator[str]:
    """Every text of ``agent.md`` its own log in the config history holds,
    newest first: a 2.0 update that replaced the file committed it."""
    from services.infra import git_writer
    repo = run.agent_dir / layout.CONFIG
    for data in git_writer.file_versions(repo, OWN_FILE, HISTORY_COMMITS, max_bytes=TEXT_MAX_BYTES):
        yield data.decode("utf-8", errors="replace")


def _from_stored_copy(run, own: OwnFile) -> Iterator[str]:
    """The copy a 2.0 update stored beside a persona it kept, at the version
    the record names (its baseline is that version's)."""
    from services.community.community_agent_updater import BESIDE_DIR
    version = str(run.old_data.get("version") or "")
    if not version:
        return
    try:
        path = path_confinement.join_under(run.agent_dir / layout.CONFIG / BESIDE_DIR, version, OWN_FILE)
        data = safe_fs.read_bytes_beneath(*agent_folder.beneath_agent(path, run.agent), max_size=TEXT_MAX_BYTES)
    except (OSError, path_confinement.PathOutsideRoot):
        return
    yield data.decode("utf-8", errors="replace")


#: Where the move looks for the text an agent was installed from, in order.
#: A text proves itself by its hash, wherever it was found.
INSTALLED_PLACES: tuple[Callable[..., Iterator[str]], ...] = (
    _from_own_file, _from_new_version, _from_history, _from_stored_copy)


def installed_text(run, own: OwnFile) -> str | None:
    """The text the agent was installed from, when the platform can prove
    it has it: a text whose SHA-256 is the record's ``baseline.persona``.
    None without a baseline or a match."""
    base = run.baseline.get("persona")
    if not base:
        return None
    for place in INSTALLED_PLACES:
        try:
            for text in place(run, own):
                if db_personas.sha256(text) == base:
                    return text
        except Exception:  # noqa: BLE001  # a place that cannot be read proves nothing
            logger.warning("persona of %s: a place of the installed text was not read", run.agent, exc_info=True)
    return None


# ── an update's persona (``community_agent_updater._run_layers``) ───────────

COMMUNITY_PIECE = "the community's text of the persona"
CATALOG_CHANGED = "The catalog changed since you looked. Look again."


def layer(run) -> None:
    """The persona's piece of an update (``community_agent_updater._Run``),
    in a worker thread. The new text is marked for the update's last write
    (``run.persona_rows``, written with the record and the version). An agent
    in two parts: nothing else; ``agent.md`` is never written. An agent whose
    persona is still one part moves to two parts (``_move``)."""
    new_text = run.new.prompt_md
    block: dict = {"version": run.new.version, "sha256": db_personas.sha256(new_text), "diff": [], "own_diff": [],
                   "own_unchanged": False}
    run.report["persona"] = block
    if not new_text.strip():
        run.report.setdefault("notes", []).append(NO_PERSONA)
        return
    heads = db_personas.community_texts(run.agent)
    if heads:
        block["diff"] = persona_diff(heads[0], new_text)
        if new_text == heads[0]:
            run.same()
        else:
            run.persona_rows.append((run.new.version, new_text, "update", block["sha256"]))
            run.replaced(COMMUNITY_PIECE)
        return
    _move(run, read_own(run.agent), new_text, block)


def _label(old_data: dict) -> str:
    return str(old_data.get("version") or "now")


def _move(run, own: OwnFile, new_text: str, block: dict) -> None:
    """The first update of an agent whose persona is still one part: two
    parts. The community's text leaves ``agent.md`` by ``managers_part``,
    compared with the new text and, when it is proven, the installed text;
    the file is committed to the history first, and written after the
    update's last write (``finish_move``). A link or a file that is not plain
    text is never written: the agent stays one part."""
    if not own.plain:
        run.report.setdefault("notes", []).append(OWN_NOT_PLAIN)
        return
    installed = installed_text(run, own)
    sha_new = block["sha256"]
    if installed is not None:
        block["diff"] = persona_diff(installed, new_text)
        # A blank text is no earlier community text: the table holds none.
        if installed.strip() and installed != new_text:
            run.persona_rows.append((_label(run.old_data), installed, "install", run.baseline.get("persona")))
    run.persona_rows.append((run.new.version, new_text, "update", sha_new))
    compared = [new_text] if installed is None else [installed, new_text]
    rest = managers_part(own.text, compared) if own.text is not None else None
    if rest is not None:
        block["own_diff"] = persona_diff(own.text or "", rest)
    # agent.md is the proven installed text: what leaves it is the
    # community's text itself, which the community's part keeps.
    block["own_unchanged"] = installed is not None and own.text == installed
    if new_text in (installed, own.text):
        run.same()
    elif installed is not None and own.text == installed:
        run.replaced(COMMUNITY_PIECE)
    if rest is None or not run.apply:
        return
    try:
        keep_in_history(run.agent, own)
    except HistoryNotSaved as exc:
        run.report.setdefault("notes", []).append(str(exc))
        return
    run.persona_finish = (db_personas.sha256(own.text or ""), rest)


async def finish_move(run) -> None:
    """After the update's last write gave the agent two parts: ``agent.md``
    becomes the managers' part, only while it still holds the bytes the
    layer read and kept. A file changed in between, or one that cannot be
    written, stays as it is, and the update ends with its note."""
    if not run.persona_finish:
        return
    sha, rest = run.persona_finish
    own = await asyncio.to_thread(read_own, run.agent)
    if not own.plain or own.text is None or db_personas.sha256(own.text) != sha:
        run.report.setdefault("notes", []).append(OWN_CHANGED_DURING)
        return
    try:
        await asyncio.to_thread(write_own, run.agent, rest)
    except OSError:
        logger.warning("persona of %s: agent.md could not be written after the move", run.agent, exc_info=True)
        run.report.setdefault("notes", []).append(OWN_NOT_WRITTEN)
        return
    await _publish_own(run.agent)

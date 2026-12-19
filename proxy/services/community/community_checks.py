"""An update's checks (``community_agent_updater._run_layers``): each check
of the new version against the agent's own, as the update of any piece. On
the weekly road a check nobody changed takes its new version and keeps its
state, mandatory or offered; one whose new version changes what it runs or
reaches waits for a manager (decision 58), and so does a new check that runs
a script, gives its judge tools or is handled by another app. Both are
offered on the Checks page (``waiting_check_versions``), and a person's
Update asks for them by name (``waits``)."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING

import config
from core import agent_folder, layout
from services.infra import safe_fs
from storage.agents import agent_store

if TYPE_CHECKING:
    from services.community.community_agent_updater import _Run

#: The kept reason of a check whose new version the weekly update leaves for a
#: manager, because it changes what the check runs or reaches (``_hold``).
VERSION_WAITS = "its new version waits for a manager"
#: The kept reason of a check the agent does not have yet that the weekly
#: update leaves for a manager, because it runs or reaches.
NEW_CHECK_WAITS = "a new check that waits for a manager"
#: The record's note of those checks: ``{name: [doc_sha, script_sha]}`` of
#: the version the agent still judges with (``held_mark``), so the next
#: update reads it as one nobody changed.
HELD_CHECKS = "held_checks"


def held_mark(local) -> tuple[str, str] | None:
    """A check as the agent has it (``local``, a ``CheckDoc``), its state
    left out, so a manager who makes it mandatory or offered does not end
    the hold; two empty hashes for a check the agent does not have."""
    from services.checks import documents
    if local is None:
        return ("", "")
    try:
        return _check_hashes(local.doc, local.script_sha256 or "", mandatory=False)
    except documents.CheckError:
        return None


def waits(record: dict, name: str, local) -> bool:
    """Whether the weekly update held the version of the check ``name``
    that the agent has now (``local``, or None for a check it does not
    have): the record's mark names what it judges with."""
    held = (record.get(HELD_CHECKS) or {}).get(name)
    mark = held_mark(local)
    return isinstance(held, list) and mark is not None and tuple(held) == mark


def stored_script_sha(script: str | None) -> str:
    """A stored copy's script hash as the record keeps it: over the script
    as a check's folder writes it."""
    from services.checks import documents
    return documents.sha256_text(documents.script_as_written(script)) if script is not None else ""


def is_record_version(record: dict, name: str, doc: dict, script_sha: str) -> bool:
    """Whether a copy of the check ``name`` beside the agent's checks is the
    version the agent's record names: the same document, its state left
    out, and the same script. The record lives in the database, which no
    session writes; the copy lies under ``/config``, which a manager's
    session can write, so the record decides what the Checks page offers
    and what the take writes."""
    from services.checks import documents
    item = next((c for c in record.get("checks") or [] if isinstance(c, dict) and c.get("name") == name), None)
    if item is None:
        return False
    try:
        return _check_hashes(doc, script_sha, mandatory=False) == _check_hashes(
            dict(item.get("doc") or {}), str(item.get("script_sha256") or ""), mandatory=False)
    except documents.CheckError:
        return False


def take(agent: str, record: dict, version: str, name: str, doc: dict, script: str | None) -> dict:
    """"Use the new version" and "Add this check" (the updater's ``take``,
    a manager's press): the stored copy is written only when it is the
    version the agent's record names, whatever its folder holds. The check
    keeps the state it has at the press, and a new check arrives offered
    (``taken``). A version the weekly update held ends its hold: the record
    marks the check no more, so a new check the manager adds and then
    removes stays removed. Blocking."""
    from fastapi import HTTPException

    from services.checks import documents
    if version != str(record.get("version") or "") or not is_record_version(
            record, name, doc, stored_script_sha(script)):
        raise HTTPException(400, "not a stored new version")
    local = documents.load_check(agent, "", name)
    held = waits(record, name, local)
    try:
        documents.write_check(agent, "", taken(local, doc), script,
                              updated_by=f"template:{record.get('slug')}@{version}")
    except documents.CheckError as e:
        raise HTTPException(400, str(e)) from e
    if held:
        marks = dict(record.get(HELD_CHECKS) or {})
        marks.pop(name, None)
        agent_store.mark_community_template(agent, version, HELD_CHECKS, marks)
    return {"status": "replaced" if local is not None else "added", "path": f"config/checks/{name}/check.json"}


def asks_again(agent: str, record: dict, name: str) -> str | None:
    """A person's Update (``consent_lines``) asks again for a check whose
    version the weekly update held: "changed" while the agent judges with
    what it had, "new" while it has no such check yet; else None."""
    from services.checks import documents
    local = documents.load_check(agent, "", name)
    if not waits(record, name, local):
        return None
    return "changed" if local is not None else "new"


def taken(local, doc: dict) -> dict:
    """The waiting version a manager takes (``take``), in the state the
    check has at the press (``local``), and a new check offered: the state
    the stored copy names is never read."""
    return dict(doc, mandatory=bool(local is not None and local.mandatory))


def _check_hashes(doc: dict, script_sha: str, *, mandatory: bool | None = None) -> tuple[str, str]:
    from services.checks import documents
    d = dict(doc)
    if mandatory is not None:
        d["mandatory"] = mandatory
    clean = documents.validate_check_doc(d, owner="")
    return documents.sha256_text(documents.canonical_json(clean)), script_sha or ""


def runs_or_reaches_more(have_doc: dict, have_script: str, new_doc: dict, new_script: str) -> bool:
    """Whether a check's new version changes what it runs or reaches: a
    script it gains or changes, a tool its judge gains, or another app's
    handler."""
    if new_script and new_script != have_script:
        return True
    old_tools = set((have_doc.get("judge") or {}).get("mcps") or [])
    if set((new_doc.get("judge") or {}).get("mcps") or []) - old_tools:
        return True
    handler = new_doc.get("handler") or None
    return handler is not None and handler != (have_doc.get("handler") or None)


def layer(run: _Run, new_data: dict) -> None:
    from services.checks import documents
    from services.community import template_app_seeder as seeder
    from services.community.community_agent_updater import _write
    old_checks = {c.name: c for c in (run.old.checks if run.old else [])}
    for item in run.new.checks:
        what = f"the check '{item.name}'"
        entry = seeder.consent_entry(new_data, "checks", item.name)
        consented = bool(entry and entry.get("sig") == item.sig)
        new_doc = dict(item.doc)
        if not consented:
            new_doc["mandatory"] = False
        local = documents.load_check(run.agent, "", item.name)
        if local is None:
            if item.name in old_checks and not waits(run.old_data, item.name, None):
                run.removed(what)
                continue
            if run.weekly and runs_or_reaches_more({}, "", new_doc, item.script_sha256 or ""):
                _hold(run, item, new_doc, ("", ""), what, new_data, reason=NEW_CHECK_WAITS)
                continue
            if run.apply:
                try:
                    documents.write_check(run.agent, "", new_doc, item.script,
                                          updated_by=f"template:{run.new.slug}@{run.new.version}")
                except documents.CheckError as e:
                    run.report["kept"].append({"what": what, "reason": f"refused: {e}", "path": "", "new_path": ""})
                    continue
            run.added(what)
            if not consented:
                run.report["offered_checks"].append(item.name)
            continue
        have = (local.doc_sha256, local.script_sha256 or "")
        if run.weekly:
            # The weekly road keeps a check's state, mandatory or offered.
            new_doc["mandatory"] = local.mandatory
        try:
            target = _check_hashes(new_doc, item.script_sha256)
        except documents.CheckError:
            target = ("", "")
        if have == target:
            run.same()
            continue
        # The installed version's check as the install wrote it (mandatory
        # when its consent covered it, else offered), and the same document
        # with only ``mandatory`` flipped — a manager's choice on the Checks
        # page, which the new version keeps.
        prev = old_checks.get(item.name)
        installed: tuple[str, str] | None = None
        flipped: tuple[str, str] | None = None
        if prev is not None:
            old_entry = seeder.consent_entry(run.old_data, "checks", item.name)
            was_mandatory = bool(prev.mandatory and old_entry and old_entry.get("sig") == prev.sig)
            if prev.doc:
                with contextlib.suppress(documents.CheckError):
                    installed = _check_hashes(prev.doc, prev.script_sha256, mandatory=was_mandatory)
                    flipped = _check_hashes(prev.doc, prev.script_sha256, mandatory=not was_mandatory)
            else:
                installed = (prev.doc_sha256, prev.script_sha256 or "")
        held = waits(run.old_data, item.name, local)
        if have == installed or (flipped is not None and flipped != installed and have == flipped) or held:
            if run.weekly:
                if runs_or_reaches_more(local.doc, local.script_sha256 or "", new_doc, item.script_sha256 or ""):
                    _hold(run, item, new_doc, held_mark(local) or have, what, new_data)
                    continue
            elif have != installed and not held:
                # A manager's flip is kept; a held version comes in force
                # only as the presser's tick says (``consent_lines``).
                new_doc["mandatory"] = local.mandatory
            if run.apply:
                try:
                    documents.write_check(run.agent, "", new_doc, item.script,
                                          updated_by=f"template:{run.new.slug}@{run.new.version}")
                except documents.CheckError as e:
                    run.report["kept"].append({"what": what, "reason": f"refused: {e}", "path": "", "new_path": ""})
                    continue
            run.replaced(what)
            if not run.weekly and not new_doc.get("mandatory") and not consented:
                run.report["offered_checks"].append(item.name)
        else:
            text = documents.canonical_json(documents.validate_check_doc(new_doc, owner=""))
            run.kept(what, "edited locally" if prev else "no record of the installed version",
                     f"config/checks/{item.name}/check.json", f"checks/{item.name}/check.json", new_text=text)
            if item.script is not None and item.script_name and run.apply:
                from services.community.template_app_seeder import guard
                _write(guard(run.agent_dir, run.beside / "checks" / item.name / item.script_name),
                       item.script)


def _hold(run: _Run, item, doc: dict, mark: tuple[str, str], what: str, new_data: dict,
          *, reason: str = VERSION_WAITS) -> None:
    """A check whose new version changes what it runs or reaches keeps
    judging with what it has, and a new one that runs or reaches is not
    added: the new version waits beside it
    (``config/community/<version>/checks/<name>/``) for a manager to take it
    (``take``, offered on the Checks page by ``waiting_check_versions``).
    The new record notes the version held (``HELD_CHECKS``)."""
    from services.checks import documents
    from services.community.community_agent_updater import _write
    from services.community.template_app_seeder import guard
    try:
        text = documents.canonical_json(documents.validate_check_doc(doc, owner=""))
    except documents.CheckError as e:
        run.report["kept"].append({"what": what, "reason": f"refused: {e}", "path": "", "new_path": ""})
        return
    run.kept(what, reason, f"config/checks/{item.name}/check.json", f"checks/{item.name}/check.json",
             new_text=text)
    new_data.setdefault(HELD_CHECKS, {})[item.name] = list(mark)
    if item.script is not None and item.script_name:
        _write(guard(run.agent_dir, run.beside / "checks" / item.name / item.script_name), item.script)


def waiting_check_versions(agent: str) -> dict[str, dict]:
    """The checks whose new version from the catalog waits beside the
    agent's for a manager: ``{name: {"new_path", "new", "description",
    "words"}}`` for each stored copy of the version the agent holds that
    differs from the live check in more than its state, and for each check
    the agent does not have yet whose version the weekly update held
    (``new``); a copy only when it is the version the agent's record names
    (``is_record_version``). ``take`` writes it. Blocking."""
    from services.checks import documents, words
    from services.community.community_agent_updater import (
        _VERSION_RE,
        BESIDE_DIR,
        _read,
    )
    data = agent_store.get_community_template_data(agent) or {}
    version = str(data.get("version") or "")
    if not version or not _VERSION_RE.match(version):
        return {}
    root = config.get_agent_dir(agent) / layout.CONFIG / BESIDE_DIR / version / "checks"
    try:
        step = next(safe_fs.walk_beneath(*agent_folder.beneath_agent(root)))
        names = sorted(step.dirs)
    except (OSError, StopIteration):
        return {}
    out: dict[str, dict] = {}
    for name in names:
        folder = root / name
        raw = _read(folder / "check.json")
        if raw is None:
            continue
        local = documents.load_check(agent, "", name)
        if local is None and not waits(data, name, None):
            continue
        try:
            doc = json.loads(raw)
            script_name = (doc.get("script") or {}).get("run") if isinstance(doc.get("script"), dict) else None
            script = _read(folder / str(script_name)) if script_name else None
            script_sha = stored_script_sha(script)
            stored = _check_hashes(doc, script_sha, mandatory=local.mandatory if local is not None else None)
        except (ValueError, AttributeError, documents.CheckError):
            continue
        if not is_record_version(data, name, doc, script_sha):
            continue
        if local is not None and stored == (local.doc_sha256, local.script_sha256 or ""):
            continue
        out[name] = {"new_path": f"{layout.CONFIG}/{BESIDE_DIR}/{version}/checks/{name}/check.json",
                     "new": local is None, "description": str(doc.get("description") or ""),
                     "words": words.check_words(words.summary_of(doc))}
    return out

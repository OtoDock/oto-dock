"""The self-config actions of the cards catalog (services/cards/actions.py
holds the shape; api/cards/cards.py registers these): an agent's change of
its own outside people, tool limits, shared library and checks. The agent's
tool proposes the card; only a person's press applies it, with the presser's
own principal through the route's own function, so the route's role rule and
its sentences hold. The routes themselves take no session token
(``auth/external_endpoints.PERSON_ROUTES``). Every card here says all its
press changes (``Action.whole_words``).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException

from api.agents import (
    knowledge_libraries as libraries_api,
    outside as outside_api,
    tool_limits as limits_api,
)
from api.checks import checks as checks_api
from core import layout
from services.cards import status as st
from services.cards.actions import (
    Action,
    Outcome,
    display,
    joined,
    one_line,
    quoted,
    sentence,
)
from services.checks import documents, words
from services.knowledge import library_rules
from services.mcp import outside_picks
from storage.knowledge import db_knowledge_libraries
from storage.pg import run_db

AGENT_FIELD = {"type": "string", "maxLength": 40}
NAMES = {"type": "array", "maxItems": 50, "items": {"type": "string", "minLength": 1, "maxLength": 200}}
FUNCTIONS = {"type": "array", "maxItems": 200, "items": {"type": "string", "minLength": 1, "maxLength": 120}}
ACCESS = {"type": "string", "enum": list(outside_picks.ACCESS_WORDS)}

#: The places a check applies to, as a person reads them: one, and several.
_PLACE_WORDS = {"chats": ("chat", "chats"), "tasks": ("task", "tasks"), "delegations": ("delegation", "delegations")}
#: At most this many check cards are open in a chat's session at once.
CHECK_CARDS_OPEN = 3


def _agent(params: dict[str, Any]) -> str:
    return str(params.get("_agent") or "")


def _labels(agent: str) -> dict[str, str]:
    """Each tool of the agent by the name a person reads."""
    from services.mcp import mcp_registry
    return {m.name: one_line(m.label or m.name) for m in mcp_registry.get_agent_mcps_all_placements(agent)}


def _functions(agent: str) -> dict[str, frozenset[str]]:
    """The function names the platform knows of each tool of the agent."""
    from services.mcp import mcp_permissions
    return {name: frozenset(mcp_permissions.known_tools(name)) for name in _labels(agent)}


def _access_words(access: str, functions: list[str], known: frozenset[str] = frozenset()) -> str:
    """A pick's access; a function the platform does not know of the tool
    stands in quotes."""
    if access == outside_picks.READ_ONLY:
        return "read only"
    if access == outside_picks.READ_WRITE:
        return "everything"
    return "only " + joined([f if f in known else quoted(f) for f in functions])


# ---------------------------------------------------------------------------
# set_outside_people
# ---------------------------------------------------------------------------

def _outside_lines(params: dict[str, Any], labels: dict[str, str], apps: dict[str, str],
                   known: dict[str, frozenset[str]] | None = None) -> list[str]:
    lines = []
    for pick in params.get("tools") or ():
        label = labels.get(pick["mcp"]) or quoted(pick["mcp"])
        functions = _access_words(pick["access"], pick.get("functions") or [],
                                  (known or {}).get(pick["mcp"], frozenset()))
        lines.append(f"{label}: {functions}.")
    for mcp in params.get("remove_tools") or ():
        lines.append(f"Removes {labels.get(mcp) or quoted(mcp)}.")
    if params.get("files") is not None:
        lines.append("Files: " + ("read only." if params["files"] == outside_picks.READ_ONLY else "read and write."))
    if params.get("web") is not None:
        lines.append("The web: " + ("on." if params["web"] else "off."))
    for folder in params.get("add_knowledge") or ():
        lines.append(f"Adds the knowledge folder {quoted(folder)}.")
    for folder in params.get("remove_knowledge") or ():
        lines.append(f"Removes the knowledge folder {quoted(folder)}.")
    if params.get("wrapup_enabled") is not None:
        lines.append("After a conversation the agent " + ("writes down what it learned."
                                                         if params["wrapup_enabled"] else "writes nothing down."))
    if params.get("shared_notes") is not None:
        lines.append("Its note for the team: " + ("on." if params["shared_notes"] else "off."))
    if params.get("wrapup_model") is not None:
        # An empty name is the page's "Same as the conversation".
        lines.append(f"The model after a conversation: {quoted(params['wrapup_model'])}." if params["wrapup_model"]
                     else "The model after a conversation: the same as the conversation.")
    for app_id in params.get("add_apps") or ():
        lines.append(f"Adds the app {apps.get(app_id) or quoted(app_id)}.")
    for app_id in params.get("remove_apps") or ():
        lines.append(f"Leaves out the app {apps.get(app_id) or quoted(app_id)}.")
    return lines


def _app_names(params: dict[str, Any]) -> dict[str, str]:
    from storage import database as task_store
    ids = [*(params.get("add_apps") or ()), *(params.get("remove_apps") or ())]
    rows = task_store.get_apps_by_ids(ids) if ids else {}
    return {i: one_line(row.get("name") or row.get("slug") or i) for i in ids if (row := rows.get(i))}


async def _outside_words(params: dict[str, Any], u) -> dict[str, str]:
    agent = _agent(params)
    labels, known = await run_db(_labels, agent), await run_db(_functions, agent)
    apps = await run_db(_app_names, params)
    return {"title": f"Change what outside people get on {await run_db(display, agent)}",
            "text": " ".join(_outside_lines(params, labels, apps, known)), "label": "Change"}


def _outside_request(params: dict[str, Any]) -> outside_api.OutsidePeopleRequest:
    return outside_api.OutsidePeopleRequest(**{k: v for k, v in params.items() if k != "_agent"})


async def _outside_check(params: dict[str, Any], u) -> str | None:
    if not _outside_lines(params, {}, {}):
        return "Name at least one thing to change."
    try:
        outside_api.manager_of(u, _agent(params))
    except HTTPException as exc:
        return sentence(str(exc.detail))
    return None


async def _outside_run(params: dict[str, Any], options: dict[str, bool], u) -> Outcome:
    refusal = await _outside_check(params, u)
    if refusal:
        return Outcome(st.OUTCOME_FAILED, refusal)
    try:
        await outside_api.set_outside_people(_agent(params), _outside_request(params), user=u)
    except HTTPException as exc:
        return Outcome(st.OUTCOME_FAILED, sentence(str(exc.detail)))
    return Outcome(st.OUTCOME_DONE, "Saved. New conversations get this.")


_PICK = {"type": "object", "required": ["mcp", "access"], "additionalProperties": False,
         "properties": {"mcp": {"type": "string", "minLength": 1, "maxLength": 120}, "access": ACCESS,
                        "functions": FUNCTIONS}}

SET_OUTSIDE_PEOPLE = Action(
    name="set_outside_people",
    schema={"type": "object", "additionalProperties": False,
            "properties": {"tools": {"type": "array", "maxItems": 50, "items": _PICK}, "remove_tools": NAMES,
                           "files": {"type": "string", "enum": list(outside_picks.FILES_WORDS)},
                           "web": {"type": "boolean"}, "add_knowledge": NAMES, "remove_knowledge": NAMES,
                           "wrapup_enabled": {"type": "boolean"}, "shared_notes": {"type": "boolean"},
                           "wrapup_model": {"type": "string", "maxLength": 120},
                           "add_apps": NAMES, "remove_apps": NAMES, "_agent": AGENT_FIELD}},
    words=_outside_words, check=_outside_check, run=_outside_run, whole_words=True,
)


# ---------------------------------------------------------------------------
# set_tool_limits
# ---------------------------------------------------------------------------

_COLUMN_WORDS = {"runs": "In its own runs", "chats": "In people's chats"}


def _limits_lines(params: dict[str, Any], labels: dict[str, str],
                  known: dict[str, frozenset[str]] | None = None) -> list[str]:
    lines = []
    for change in params.get("tools") or ():
        label = labels.get(change["mcp"]) or quoted(change["mcp"])
        for column in limits_api.SET_HERE:
            limit = change.get(column)
            if limit is not None:
                functions = _access_words(limit["access"], limit.get("functions") or [],
                                          (known or {}).get(change["mcp"], frozenset()))
                lines.append(f"{_COLUMN_WORDS[column]}, {label}: {functions}.")
    for item in params.get("remove") or ():
        lines.append(f"Removes the limit on {labels.get(item['mcp']) or quoted(item['mcp'])} "
                     f"{_COLUMN_WORDS.get(item['governs'], item['governs']).lower()}.")
    return lines


async def _limits_words(params: dict[str, Any], u) -> dict[str, str]:
    agent = _agent(params)
    labels, known = await run_db(_labels, agent), await run_db(_functions, agent)
    return {"title": f"Change what {await run_db(display, agent)} may use",
            "text": " ".join(_limits_lines(params, labels, known)), "label": "Change"}


def _limits_request(params: dict[str, Any]) -> limits_api.ToolLimitsRequest:
    return limits_api.ToolLimitsRequest(**{k: v for k, v in params.items() if k != "_agent"})


async def _limits_check(params: dict[str, Any], u) -> str | None:
    if not _limits_lines(params, {}):
        return "Name at least one limit to change."
    agent = _agent(params)
    try:
        outside_api.manager_of(u, agent)
        # An agent asks only for a tighter limit; a manager lifts one in the
        # agent's settings. Judged at the draw and again at the press: a limit
        # a manager tightened meanwhile is never loosened by the card.
        await run_db(limits_api.check_tightens, agent, _limits_request(params))
    except HTTPException as exc:
        return sentence(str(exc.detail))
    return None


async def _limits_run(params: dict[str, Any], options: dict[str, bool], u) -> Outcome:
    refusal = await _limits_check(params, u)
    if refusal:
        return Outcome(st.OUTCOME_FAILED, refusal)
    try:
        await limits_api.set_tool_limits(_agent(params), _limits_request(params), user=u)
    except HTTPException as exc:
        return Outcome(st.OUTCOME_FAILED, sentence(str(exc.detail)))
    return Outcome(st.OUTCOME_DONE, "Saved. New sessions get this.")


_COLUMN = {"type": "object", "required": ["access"], "additionalProperties": False,
           "properties": {"access": ACCESS, "functions": FUNCTIONS}}

SET_TOOL_LIMITS = Action(
    name="set_tool_limits",
    schema={"type": "object", "additionalProperties": False,
            "properties": {"tools": {"type": "array", "maxItems": 50, "items": {
                "type": "object", "required": ["mcp"], "additionalProperties": False,
                "properties": {"mcp": {"type": "string", "minLength": 1, "maxLength": 120},
                               "runs": _COLUMN, "chats": _COLUMN}}},
                "remove": {"type": "array", "maxItems": 50, "items": {
                    "type": "object", "required": ["mcp", "governs"], "additionalProperties": False,
                    "properties": {"mcp": {"type": "string", "minLength": 1, "maxLength": 120},
                                   "governs": {"type": "string", "enum": list(limits_api.SET_HERE)}}}},
                "_agent": AGENT_FIELD}},
    words=_limits_words, check=_limits_check, run=_limits_run, whole_words=True,
)


# ---------------------------------------------------------------------------
# share_library
# ---------------------------------------------------------------------------

def _share_facts(params: dict[str, Any]) -> tuple[str, str, str, list[str]]:
    """The agent's name, the library's folder, its current name and the
    agents that read it."""
    agent = _agent(params)
    sub = library_rules.normalize_subdir(str(params.get("subdir") or ""))
    current = db_knowledge_libraries.library_name(agent, sub) if db_knowledge_libraries.is_promoted(agent, sub) else ""
    readers = [display(c["consumer_agent"]) for c in db_knowledge_libraries.consumers_of(agent, sub)]
    return display(agent), sub, current, readers


async def _share_words(params: dict[str, Any], u) -> dict[str, str]:
    agent_name, sub, current, readers = await run_db(_share_facts, params)
    folder = quoted(f"{layout.KNOWLEDGE}/{sub}" if sub else layout.KNOWLEDGE)
    if params["enable"]:
        name = quoted(str(params.get("name") or "").strip())
        title = (f"Rename the library {quoted(current)} of {agent_name}" if current
                 else f"Share a library of {agent_name}")
        return {"title": title, "text": f"Other agents can then be given the folder {folder} as the library {name}.",
                "label": "Share"}
    text = (f"The agents that read it lose it: {joined(readers)}." if readers
            else "No other agent reads it now.")
    return {"title": f"Stop sharing the library {quoted(current or sub or layout.KNOWLEDGE)}", "text": text,
            "label": "Stop sharing"}


async def _share_check(params: dict[str, Any], u) -> str | None:
    agent = _agent(params)
    if u.acting_sub is None:
        return "Only a person signed in can press this card."
    from auth import roles
    if not roles.is_creator_or_above(u.role):
        return "Only admins and creators share libraries."
    if not library_rules.may_wire_library(u, agent):
        return library_rules.NOT_YOUR_LIBRARY_AGENT
    if params["enable"]:
        return library_rules.library_name_problem(str(params.get("name") or ""))
    sub = library_rules.normalize_subdir(str(params.get("subdir") or ""))
    if not await run_db(db_knowledge_libraries.is_promoted, agent, sub):
        return "This library is not shared."
    return None


async def _share_run(params: dict[str, Any], options: dict[str, bool], u) -> Outcome:
    refusal = await _share_check(params, u)
    if refusal:
        return Outcome(st.OUTCOME_FAILED, refusal)
    req = libraries_api.LibraryToggleRequest(enabled=bool(params["enable"]), name=str(params.get("name") or ""),
                                             subdir=str(params.get("subdir") or ""))
    try:
        await libraries_api.set_knowledge_library(_agent(params), req, user=u)
    except HTTPException as exc:
        return Outcome(st.OUTCOME_FAILED, sentence(str(exc.detail)))
    if params["enable"]:
        return Outcome(st.OUTCOME_DONE, f"The library {quoted(str(params.get('name') or '').strip())} "
                                        f"of {await run_db(display, _agent(params))} is now shared.")
    return Outcome(st.OUTCOME_DONE, "The library is no longer shared.")


SHARE_LIBRARY = Action(
    name="share_library",
    schema={"type": "object", "required": ["enable"], "additionalProperties": False,
            "properties": {"enable": {"type": "boolean"}, "name": {"type": "string", "maxLength": 64},
                           "subdir": {"type": "string", "maxLength": 200}, "_agent": AGENT_FIELD}},
    words=_share_words, check=_share_check, run=_share_run, whole_words=True,
)


# ---------------------------------------------------------------------------
# save_check, remove_check
# ---------------------------------------------------------------------------

def _check_session_refusal(u) -> str | None:
    """The checks' own rules for the asking session (``checks.not_capped``,
    ``checks.not_a_run``): a session built below its person's role, and a
    task's or a delegation's run, set up no check. It reads the session's
    chat: ``run_db``."""
    try:
        checks_api.not_capped(u)
        checks_api.not_a_run(u)
    except HTTPException as exc:
        return sentence(str(exc.detail))
    return None


def _manager_refusal(u, agent: str) -> str | None:
    from api._guards import require_manager
    from auth.providers import require_agent_access
    try:
        require_agent_access(u, agent)
        require_manager(u, agent, detail=checks_api.MANAGER_DETAIL)
    except HTTPException as exc:
        return sentence(str(exc.detail))
    return None


def _where_line(doc: dict) -> str:
    """Where the check applies, only where that differs from the default (a
    check people may attach to a chat, a task and a delegation): a mandatory
    check, or one limited to fewer places. ``doc`` is the saved copy."""
    places = [p for p in documents.APPLIES if p in doc["applies"]]
    if doc["mandatory"]:
        return "It is required on every " + joined([_PLACE_WORDS[p][0] for p in places]) + "."
    if len(places) < len(documents.APPLIES):
        return "People may attach it to " + joined([_PLACE_WORDS[p][1] for p in places]) + " only."
    return ""


def _unknown_tool(judge: dict) -> str:
    """The first of a judge's tools the platform has not installed, or ""."""
    from services.mcp import mcp_registry
    return next((str(n) for n in judge.get("mcps") or [] if mcp_registry.get_manifest(str(n)) is None), "")


async def _save_words(params: dict[str, Any], u) -> dict[str, str]:
    """Short lines, each shown only when it applies, each on a line of its
    own, read from the document as the press will save it (the validator's
    copy). The agent's own words (its description) stand in quotes after a
    lead that says whose they are. The opened card holds the whole check
    and its script."""
    agent, name = _agent(params), str(params["name"])
    doc = documents.validate_check_doc({**dict(params["doc"]), "name": name})
    exists = await run_db(documents.load_check, agent, "", name) is not None
    lines = [_where_line(doc)]
    if doc["description"]:
        lines.append(f"The agent says: {quoted(doc['description'])}")
    lines += words.run_lines(words.summary_of(doc))
    verb = "Replace" if exists else "Save"
    return {"title": f"{verb} the check {quoted(name)} on {await run_db(display, agent)}",
            "text": "\n".join(line for line in lines if line), "label": verb}


def _check_fit(params: dict[str, Any]) -> str:
    """The route's own sizes (``documents.validate_check_doc``,
    ``documents.write_check``), never the card's JSON cap."""
    if len(json.dumps(params.get("doc") or {}, default=str)) > documents.MAX_DOC_BYTES:
        return f"The document is larger than {documents.MAX_DOC_BYTES // 1024} KB."
    if len(str(params.get("script") or "").encode("utf-8")) > documents.MAX_SCRIPT_BYTES:
        return f"The script is larger than {documents.MAX_SCRIPT_BYTES // 1024} KB."
    return ""


def _script_run(params: dict[str, Any]) -> str:
    script = (params.get("doc") or {}).get("script")
    return str(script.get("run") or "") if isinstance(script, dict) else ""


async def _save_settle(params: dict[str, Any], u) -> dict[str, Any]:
    """A save with no script text keeps the script the check's folder holds
    (``documents.write_check``): that text is read here, so the card shows
    the script that will run and the press writes exactly it."""
    run = _script_run(params)
    if params.get("script") is not None or not run:
        return params
    kept = await run_db(documents.kept_script, _agent(params), "", str(params["name"]), run)
    return {**params, "script": kept} if kept is not None else params


async def _save_check(params: dict[str, Any], u) -> str | None:
    agent = _agent(params)
    refusal = await run_db(_check_session_refusal, u) or await run_db(_manager_refusal, u, agent)
    if refusal:
        return refusal
    doc = dict(params["doc"])
    doc["name"] = params["name"]
    try:
        clean = documents.validate_check_doc(doc)
    except documents.CheckError as exc:
        return sentence(str(exc))
    run = _script_run(params)
    if run and params.get("script") is None:
        return f"The check's folder holds no script {quoted(run)}. Send its text."
    unknown = _unknown_tool(clean.get("judge") or {})
    if unknown:
        return f"No tool named {quoted(unknown)} is installed, so the judge cannot use it."
    return await run_db(documents.judge_envelope_problem, agent, clean.get("judge") or {})


async def _save_run(params: dict[str, Any], options: dict[str, bool], u) -> Outcome:
    agent, name = _agent(params), str(params["name"])
    refusal = await run_db(_manager_refusal, u, agent)
    if refusal:
        return Outcome(st.OUTCOME_FAILED, refusal)
    body = checks_api.CheckBody(doc=dict(params["doc"]), script=params.get("script"))
    try:
        await checks_api.put_check(agent, name, body, user=u)
    except HTTPException as exc:
        return Outcome(st.OUTCOME_FAILED, sentence(str(exc.detail)))
    return Outcome(st.OUTCOME_DONE, f"The check {quoted(name)} is saved on {await run_db(display, agent)}.")


def _check_detail(params: dict[str, Any]) -> dict[str, Any]:
    doc = dict(params.get("doc") or {})
    doc["name"] = params.get("name")
    return {"document": json.dumps(doc, indent=2, ensure_ascii=False, default=str),
            "script": str(params.get("script") or "")}


CHECK_NAME = {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{0,63}$"}

SAVE_CHECK = Action(
    name="save_check",
    schema={"type": "object", "required": ["name", "doc"], "additionalProperties": False,
            "properties": {"name": CHECK_NAME, "doc": {"type": "object"},
                           "script": {"type": ["string", "null"]}, "_agent": AGENT_FIELD}},
    words=_save_words, check=_save_check, run=_save_run, whole_words=True,
    params_fit=_check_fit, detail=_check_detail, open_cap=CHECK_CARDS_OPEN, settle=_save_settle,
)


async def _remove_words(params: dict[str, Any], u) -> dict[str, str]:
    agent, name = _agent(params), str(params["name"])
    it = await run_db(documents.load_check, agent, "", name)
    text = ("It no longer judges every chat, task and delegation of this agent." if it is not None and it.mandatory
            else "It no longer judges this agent's work.")
    return {"title": f"Remove the check {quoted(name)} from {await run_db(display, agent)}", "text": text,
            "label": "Remove"}


async def _remove_check(params: dict[str, Any], u) -> str | None:
    agent = _agent(params)
    refusal = await run_db(_check_session_refusal, u) or await run_db(_manager_refusal, u, agent)
    if refusal:
        return refusal
    if await run_db(documents.load_check, agent, "", str(params["name"])) is None:
        return "No such check."
    return None


async def _remove_run(params: dict[str, Any], options: dict[str, bool], u) -> Outcome:
    agent, name = _agent(params), str(params["name"])
    refusal = await run_db(_manager_refusal, u, agent)
    if refusal:
        return Outcome(st.OUTCOME_FAILED, refusal)
    try:
        await checks_api.delete_check(agent, name, user=u)
    except HTTPException as exc:
        return Outcome(st.OUTCOME_FAILED, sentence(str(exc.detail)))
    return Outcome(st.OUTCOME_DONE, f"The check {quoted(name)} is removed from {await run_db(display, agent)}.")


REMOVE_CHECK = Action(
    name="remove_check",
    schema={"type": "object", "required": ["name"], "additionalProperties": False,
            "properties": {"name": CHECK_NAME, "_agent": AGENT_FIELD}},
    words=_remove_words, check=_remove_check, run=_remove_run, whole_words=True,
)


ACTIONS: tuple[Action, ...] = (SET_OUTSIDE_PEOPLE, SET_TOOL_LIMITS, SHARE_LIBRARY, SAVE_CHECK, REMOVE_CHECK)


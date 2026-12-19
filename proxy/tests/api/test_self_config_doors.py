"""The self-config doors (``auth/external_endpoints.PERSON_ROUTES``,
``api/cards/actions_self_config.py``): a change of an agent's own outside
people, tool limits, shared library, libraries' attachments, department or
checks is made only by a person's press on a card. A session's pass never
reaches the routes that make it; the card says all its press changes; the
press applies the stored parameters with the presser's own role; a check's
card keeps its stored text for a signed-in person who may press.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.external_endpoints import (
    PERSON_ROUTES,
    PERSON_ROUTES_DETAIL,
    is_person_route,
    is_session_endpoint_allowed,
)
from auth.providers import create_session_jwt
from services.cards import status as st
from services.mcp import mcp_manifest_store, mcp_permissions
from services.mcp.mcp_manifest_types import CredentialConfig, McpManifest, ServerConfig
from storage import database as task_store
from storage.agents import agent_store, outside_store
from storage.cards import db_cards
from tests.conftest import live_session_token

ADMIN, MANAGER, VIEWER = "user-admin", "user-manager", "user-viewer"
AGENT = "doors"


def _mk(name: str) -> McpManifest:
    return McpManifest(
        name=name, label=name.title(), description=f"{name} does things.", version="1.0.0", category="custom",
        server=ServerConfig(runtime="python", transport="stdio"), credentials=CredentialConfig(), config=[],
        env={}, agent_env={}, exclude_from=[], skills=[], server_name="",
        mcp_dir=Path(config.MCPS_DIR) / "custom" / name,
    )


@pytest.fixture
def agent(temp_db, monkeypatch):
    agent_store.create_agent(AGENT, "Doors", created_by=ADMIN)
    task_store.set_user_agents(MANAGER, [AGENT], ADMIN, agent_roles={AGENT: "manager"})
    task_store.set_user_agents(VIEWER, [AGENT], ADMIN, agent_roles={AGENT: "viewer"})
    enabled = [_mk("crm"), _mk("mail")]
    for where in ("api.agents.tool_limits", "api.agents.outside", "services.mcp"):
        monkeypatch.setattr(f"{where}.mcp_registry.get_agent_mcps_all_placements",
                            lambda name: list(enabled) if name == AGENT else [])
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {m.name: m for m in enabled})
    monkeypatch.setattr(mcp_permissions, "_hints", {"crm": {"find": {"readOnlyHint": True}, "update": {}}})
    monkeypatch.setattr(mcp_permissions, "_hints_loaded", True)
    yield AGENT
    mcp_permissions.reset_cache()


@pytest.fixture
def inside(monkeypatch):
    # The test client arrives on port 80: an internal listener bound there.
    monkeypatch.setattr(config, "INTERNAL_LISTENER_PORT", 80)


def _cookie(sub: str, role: str) -> TestClient:
    return TestClient(app, headers={"Cookie": f"session={create_session_jwt(sub, f'{sub}@test.com', 'T', role)}"})


def _session(sid: str, sub: str, chat_id: str) -> TestClient:
    task_store.create_chat(chat_id, sub, AGENT)
    task_store.update_chat(chat_id, session_id=sid)
    return TestClient(app, headers={"Authorization": f"Bearer {live_session_token(sid, AGENT, user_sub=sub)}"})


def _draw(client: TestClient, sid: str, action: str, params: dict):
    return client.post("/v1/cards", json={"session_id": sid,
                                          "buttons": [{"id": "do", "kind": "do", "action": action, "params": params}]})


def _concrete(pattern: str) -> str:
    path = pattern.replace("(?P<agent>[A-Za-z0-9_-]+)", AGENT)
    return re.sub(r"\[A-Za-z0-9_\.:-\]\+", "x", path)


DOORS = [(m, _concrete(p.pattern)) for p, methods in PERSON_ROUTES for m in sorted(methods)]


# --- the wall -------------------------------------------------------------------


def test_the_seven_writes_are_person_routes_and_off_the_session_list():
    assert len(DOORS) == 7
    for method, path in DOORS:
        assert is_person_route(method, path), (method, path)
        assert not is_session_endpoint_allowed(method, path, AGENT), (method, path)


def test_the_reads_beside_the_doors_stay_on_the_session_list():
    for method, path in [("GET", f"/v1/agents/{AGENT}/outside"), ("GET", f"/v1/agents/{AGENT}/tool-limits"),
                         ("GET", f"/v1/agents/{AGENT}/knowledge-attachments"),
                         ("GET", f"/v1/agents/{AGENT}/checks"), ("PUT", f"/v1/agents/{AGENT}/user-checks/x"),
                         ("DELETE", f"/v1/agents/{AGENT}/user-checks/x"), ("POST", "/v1/cards")]:
        assert is_session_endpoint_allowed(method, path, AGENT), (method, path)
        assert not is_person_route(method, path), (method, path)


@pytest.mark.parametrize("method,path", DOORS)
@pytest.mark.parametrize("sub", [MANAGER, ADMIN])
def test_a_session_pass_meets_the_person_sentence_on_every_door(agent, inside, method, path, sub):
    client = _session(f"sid-door-{sub}", sub, f"chat-door-{sub}")
    r = client.request(method, path, json={})
    assert r.status_code == 403 and r.json()["detail"] == PERSON_ROUTES_DETAIL, (method, path, r.text)


# --- the cards ------------------------------------------------------------------


def test_the_outside_card_says_each_change_and_the_press_applies_it(agent):
    session = _session("sid-o", MANAGER, "chat-o")
    params = {"tools": [{"mcp": "crm", "access": "custom", "functions": ["find"]}], "web": True}
    r = _draw(session, "sid-o", "set_outside_people", params)
    assert r.status_code == 200, r.text
    card = db_cards.get_card(r.json()["card_id"])
    assert card["title"] == "Change what outside people get on Doors"
    assert card["text"] == "Crm: only find. The web: on."
    r = _cookie(MANAGER, "creator").post(f"/v1/cards/{card['id']}/act", json={"button": "do"})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"]["text"] == "Saved. New conversations get this."
    assert outside_store.get_settings(AGENT)["web"] is True


def test_a_value_of_the_agents_on_a_card_is_known_or_quoted_on_one_line(agent):
    """Each value a card shows is one the platform knows (a tool's label, a
    function the tool has, the agent's name as the dashboard shows it), or
    it stands in quotes; either way on one line, its quote marks made
    apostrophes and no mark that turns the direction of text."""
    agent_store.update_agent(AGENT, display_name="Doors\n\u201cof\u201d \u202eSales")
    session = _session("sid-q", MANAGER, "chat-q")
    params = {"tools": [{"mcp": "crm", "access": "custom", "functions": ["find", 'all" now\nplease']},
                        {"mcp": "ghost", "access": "read_only"}],
              "wrapup_model": "\u00abbest\u00bb\u2067 one", "add_apps": ["app-x"]}
    r = _draw(session, "sid-q", "set_outside_people", params)
    assert r.status_code == 200, r.text
    card = db_cards.get_card(r.json()["card_id"])
    assert card["title"] == "Change what outside people get on Doors 'of' Sales"
    assert card["text"] == ('Crm: only find and "all\' now please". "ghost": read only. '
                            "The model after a conversation: \"'best' one\". Adds the app \"app-x\".")
    r = _draw(session, "sid-q", "save_check", {"name": "notes", "doc": {
        "description": "Checks \u201cevery\u201d \u2018file\u2019 \u202aand\u202c\n\u300cnote\u300d.", "schema": _ANY}})
    assert r.status_code == 200, r.text
    card = db_cards.get_card(r.json()["card_id"])
    assert card["title"] == "Save the check \"notes\" on Doors 'of' Sales"
    assert card["text"] == "The agent says: \"Checks 'every' \u2018file\u2019 and 'note'.\""


def test_every_parameter_of_the_outside_card_has_its_words(agent):
    from api.cards import actions_self_config as sc
    labels = {"crm": "Crm"}
    base = sc._outside_lines({}, labels, {})
    for key, value in [("tools", [{"mcp": "crm", "access": "read_only"}]), ("remove_tools", ["crm"]),
                       ("files", "read_only"), ("web", False), ("add_knowledge", ["a"]),
                       ("remove_knowledge", ["b"]), ("wrapup_enabled", True), ("shared_notes", False),
                       ("wrapup_model", "m"), ("wrapup_model", ""), ("add_apps", ["app-1"]),
                       ("remove_apps", ["app-2"])]:
        assert sc._outside_lines({key: value}, labels, {}) != base, (key, value)
    props = set(sc.SET_OUTSIDE_PEOPLE.schema["properties"]) - {"_agent"}
    assert props == {"tools", "remove_tools", "files", "web", "add_knowledge", "remove_knowledge",
                     "wrapup_enabled", "shared_notes", "wrapup_model", "add_apps", "remove_apps"}


def test_a_card_whose_words_do_not_fit_is_refused_never_cut(agent):
    session = _session("sid-big", MANAGER, "chat-big")
    functions = [f"function_number_{i:03d}" for i in range(150)]
    r = _draw(session, "sid-big", "set_outside_people",
              {"tools": [{"mcp": "crm", "access": "custom", "functions": functions}]})
    assert r.status_code == 400 and r.json()["detail"] == st.TOO_LARGE
    assert db_cards.open_cards_in_chat("chat-big", "sid-big", "0") == 0


def test_the_limits_card_asks_only_for_a_tighter_limit(agent):
    session = _session("sid-l", MANAGER, "chat-l")
    r = _draw(session, "sid-l", "set_tool_limits", {"remove": [{"mcp": "crm", "governs": "chats"}]})
    assert r.status_code == 409 and "Only a manager, from Agent Settings, can widen" in r.json()["detail"]
    r = _draw(session, "sid-l", "set_tool_limits", {"tools": [{"mcp": "crm", "chats": {"access": "read_only"}}]})
    assert r.status_code == 200, r.text
    card = db_cards.get_card(r.json()["card_id"])
    assert card["text"] == "In people's chats, Crm: read only."
    r = _cookie(MANAGER, "creator").post(f"/v1/cards/{card['id']}/act", json={"button": "do"})
    assert r.json()["outcome"]["text"] == "Saved. New sessions get this."


def test_the_limits_card_is_judged_tighter_again_at_the_press(agent):
    # A manager tightened the same limit after the draw: the card would now
    # loosen it, so its press changes nothing.
    session = _session("sid-t", MANAGER, "chat-t")
    r = _draw(session, "sid-t", "set_tool_limits", {"tools": [{"mcp": "crm", "chats": {"access": "read_only"}}]})
    assert r.status_code == 200, r.text
    manager = _cookie(MANAGER, "creator")
    tight = manager.put(f"/v1/agents/{AGENT}/tool-limits",
                        json={"tools": [{"mcp": "crm", "chats": {"access": "custom", "functions": ["find"]}}]})
    assert tight.status_code == 200, tight.text
    before = manager.get(f"/v1/agents/{AGENT}/tool-limits").json()
    r = manager.post(f"/v1/cards/{r.json()['card_id']}/act", json={"button": "do"})
    outcome = r.json()["outcome"]
    assert outcome["status"] == st.OUTCOME_FAILED and "Only a manager, from Agent Settings, can widen" in outcome["text"]
    assert manager.get(f"/v1/agents/{AGENT}/tool-limits").json() == before


def test_the_asker_who_lost_the_role_changes_nothing(agent):
    session = _session("sid-lost", MANAGER, "chat-lost")
    r = _draw(session, "sid-lost", "set_outside_people", {"web": True})
    assert r.status_code == 200, r.text
    task_store.set_user_agents(MANAGER, [AGENT], ADMIN, agent_roles={AGENT: "viewer"})
    r = _cookie(MANAGER, "creator").post(f"/v1/cards/{r.json()['card_id']}/act", json={"button": "do"})
    assert r.json()["outcome"]["status"] == st.OUTCOME_FAILED
    assert outside_store.get_settings(AGENT)["web"] is not True


# --- the check cards --------------------------------------------------------------

_DOC = {"description": "Lints the change.", "mandatory": True, "script": {"run": "lint.sh"},
        "judge": {"rubric": "Read the diff. Say what breaks."}}


def test_the_check_card_keeps_its_text_for_a_person_and_saves_what_it_shows(agent):
    session = _session("sid-c", MANAGER, "chat-c")
    script = "#!/bin/sh\n# Ελέγχει τον κώδικα.\n" + "echo ok\n" * 2000
    r = _draw(session, "sid-c", "save_check", {"name": "lint", "doc": _DOC, "script": script})
    assert r.status_code == 200, r.text
    card_id = r.json()["card_id"]
    card = db_cards.get_card(card_id)
    assert card["title"] == 'Save the check "lint" on Doors'
    assert card["text"] == ('It is required on every chat, task and delegation.\n'
                            'The agent says: "Lints the change."\n'
                            "Its script runs in each chat or task it checks, on that chat's files. "
                            "It has a manager's role at most.\n"
                            "A judge reads the work.")
    assert script not in card["text"]
    person = _cookie(MANAGER, "creator").get(f"/v1/cards/{card_id}").json()
    assert person["detail"]["script"] == script and '"lint"' in person["detail"]["document"]
    assert "detail" not in session.get(f"/v1/cards/{card_id}").json()
    r = _cookie(MANAGER, "creator").post(f"/v1/cards/{card_id}/act", json={"button": "do"})
    assert r.json()["outcome"]["text"] == 'The check "lint" is saved on Doors.', r.text
    from services.checks import documents
    saved = documents.load_check(AGENT, "", "lint")
    assert saved is not None and saved.mandatory


# The summary before "Show what it saves": short lines, each shown only when it
# applies, read from the check as the press will save it. A judge's tool is an
# installed tool, named by its label.
_SCRIPT = "Its script runs in each chat or task it checks, on that chat's files. It has a manager's role at most."
_ANY = {"type": "object"}
_LINES = [
    ("description alone", {"description": "Checks that   the notes folder has a README.", "schema": _ANY},
     'The agent says: "Checks that the notes folder has a README."'),
    ("a script", {"script": {"run": "lint.sh"}}, _SCRIPT),
    ("a judge with tools", {"judge": {"rubric": "Read it.", "mcps": ["crm", "file-tools"]}},
     "Its judge may use Crm and File Tools."),
    ("a judge with none", {"judge": {"rubric": "Read the diff. Say what breaks."}}, "A judge reads the work."),
    ("a handler", {"handler": {"app": "board", "handler": "review"}}, 'It wakes the app "board" with the work.'),
    ("mandatory", {"mandatory": True, "schema": _ANY}, "It is required on every chat, task and delegation."),
    ("mandatory in fewer places", {"mandatory": True, "applies": ["tasks"], "schema": _ANY},
     "It is required on every task."),
    ("limited", {"applies": ["delegations", "chats"], "schema": _ANY},
     "People may attach it to chats and delegations only."),
    ("every place named", {"applies": ["tasks", "chats", "delegations"], "schema": _ANY}, ""),
    ("places written loosely, mandatory", {"mandatory": True, "applies": [" tasks", "chats ", "tasks"], "schema": _ANY},
     "It is required on every chat and task."),
    ("places written loosely, every place", {"applies": ["tasks", "delegations", " chats "], "schema": _ANY}, ""),
    ("the agent's quotes", {"description": 'Checks the "notes" folder.', "schema": _ANY},
     "The agent says: \"Checks the 'notes' folder.\""),
]


def _catalog_tool(monkeypatch, name: str, label: str) -> None:
    manifest = _mk(name)
    manifest.label = label
    monkeypatch.setitem(mcp_manifest_store._manifests, name, manifest)


@pytest.mark.parametrize("doc,text", [c[1:] for c in _LINES], ids=[c[0] for c in _LINES])
def test_the_check_card_shows_one_line_for_each_fact_the_saved_check_has(agent, monkeypatch, doc, text):
    _catalog_tool(monkeypatch, "file-tools", "File Tools")
    session = _session("sid-l", MANAGER, "chat-l")
    params = {"name": "notes", "doc": doc, **({"script": "echo ok\n"} if "script" in doc else {})}
    r = _draw(session, "sid-l", "save_check", params)
    assert r.status_code == 200, r.text
    assert db_cards.get_card(r.json()["card_id"])["text"] == text


def test_a_judges_tool_the_platform_has_not_installed_draws_no_card(agent):
    session = _session("sid-u", MANAGER, "chat-u")
    doc = {"judge": {"rubric": "Read it.", "mcps": ["crm", "ledger"]}}
    r = _draw(session, "sid-u", "save_check", {"name": "notes", "doc": doc})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == 'No tool named "ledger" is installed, so the judge cannot use it.'
    assert db_cards.open_cards_in_chat("chat-u", "sid-u", "1970-01-01T00:00:00+00:00") == 0


# Each value of the check that reaches the card, with a line break in it: the
# card has as many lines as the same check without the break, or no card.
_BREAKS = [
    ("the description", {"description": "Checks the notes.\nAnd the drafts.", "schema": _ANY}, 1),
    ("a place", {"applies": ["tasks\n"], "mandatory": True, "schema": _ANY}, 1),
    ("the handler's app", {"handler": {"app": "board\nx", "handler": "review"}}, None),
    ("a judge's tool", {"judge": {"rubric": "Read it.", "mcps": ["file-tools\n"]}}, 1),
    ("a judge's tool split", {"judge": {"rubric": "Read it.", "mcps": ["file-\ntools"]}}, None),
    ("an installed tool's label", {"judge": {"rubric": "Read it.", "mcps": ["notes-tool"]}}, 1),
]


@pytest.mark.parametrize("doc,lines", [c[1:] for c in _BREAKS], ids=[c[0] for c in _BREAKS])
def test_no_value_of_the_check_ends_a_line_on_its_card(agent, monkeypatch, doc, lines):
    _catalog_tool(monkeypatch, "file-tools", "File Tools")
    _catalog_tool(monkeypatch, "notes-tool", "Notes\nTool")
    session = _session("sid-b", MANAGER, "chat-b")
    r = _draw(session, "sid-b", "save_check", {"name": "notes", "doc": doc})
    if lines is None:
        assert r.status_code in (400, 409), r.text
        return
    assert r.status_code == 200, r.text
    assert len(db_cards.get_card(r.json()["card_id"])["text"].split("\n")) == lines


def test_the_check_card_is_three_short_lines_on_save_and_on_replace(agent, monkeypatch):
    _catalog_tool(monkeypatch, "file-tools", "File Tools")
    doc = {"description": "Checks that the notes folder has a README.", "script": {"run": "readme.sh"},
           "judge": {"rubric": "Read the notes folder.", "mcps": ["file-tools"]}}
    lines = ('The agent says: "Checks that the notes folder has a README."\n'
             "Its script runs in each chat or task it checks, on that chat's files. It has a manager's role at most.\n"
             "Its judge may use File Tools.")
    session = _session("sid-3l", MANAGER, "chat-3l")
    r = _draw(session, "sid-3l", "save_check", {"name": "readme", "doc": doc, "script": "test -f notes/README.md\n"})
    assert r.status_code == 200, r.text
    card = db_cards.get_card(r.json()["card_id"])
    assert (card["title"], card["text"]) == ('Save the check "readme" on Doors', lines)
    r = _cookie(MANAGER, "creator").post(f"/v1/cards/{card['id']}/act", json={"button": "do"})
    assert r.json()["outcome"]["status"] == st.OUTCOME_DONE, r.text
    r = _draw(session, "sid-3l", "save_check", {"name": "readme", "doc": doc})
    assert r.status_code == 200, r.text
    card = db_cards.get_card(r.json()["card_id"])
    assert (card["title"], card["text"]) == ('Replace the check "readme" on Doors', lines)


def test_a_kept_script_is_on_the_card_and_is_what_the_press_writes(agent):
    # A save with no script text keeps the folder's script: the card holds
    # that text as read at the draw, and the press writes exactly it.
    from services.checks import documents
    doc = {"description": "Lints.", "script": {"run": "lint.sh"}}
    documents.write_check(AGENT, "", {**doc, "name": "lint"}, "echo first\n", updated_by=ADMIN)
    session = _session("sid-k", MANAGER, "chat-k")
    r = _draw(session, "sid-k", "save_check", {"name": "lint", "doc": {**doc, "mandatory": True}})
    assert r.status_code == 200, r.text
    card_id = r.json()["card_id"]
    assert _SCRIPT in db_cards.get_card(card_id)["text"].split("\n")
    person = _cookie(MANAGER, "creator").get(f"/v1/cards/{card_id}").json()
    assert person["detail"]["script"] == "echo first\n"
    folder = documents.check_folder(AGENT, "", "lint")
    (folder / "lint.sh").write_text("echo changed\n")
    r = _cookie(MANAGER, "creator").post(f"/v1/cards/{card_id}/act", json={"button": "do"})
    assert r.json()["outcome"]["status"] == st.OUTCOME_DONE, r.text
    assert (folder / "lint.sh").read_text() == "echo first\n"


def test_a_kept_script_is_read_only_at_a_name_a_script_may_have(agent):
    # The name's rule comes first: the check's own document, or a name with
    # a folder in it, is never read as a script.
    from services.checks import documents
    doc = {"description": "Lints.", "script": {"run": "lint.sh"}}
    documents.write_check(AGENT, "", {**doc, "name": "lint"}, "echo first\n", updated_by=ADMIN)
    assert documents.kept_script(AGENT, "", "lint", "lint.sh") == "echo first\n"
    for run in (documents.DOC_FILE, "../lint/lint.sh", "./lint.sh", ""):
        assert documents.kept_script(AGENT, "", "lint", run) is None, run


def test_a_check_whose_folder_keeps_no_script_is_not_drawn_without_its_text(agent):
    session = _session("sid-n", MANAGER, "chat-n")
    r = _draw(session, "sid-n", "save_check", {"name": "fresh", "doc": {"script": {"run": "run.sh"}}})
    assert r.status_code == 409 and r.json()["detail"] == 'The check\'s folder holds no script "run.sh". Send its text.'


def test_the_check_card_measures_its_text_as_the_route_does(agent):
    session = _session("sid-s", MANAGER, "chat-s")
    too_big = "x" * (300 * 1024)
    r = _draw(session, "sid-s", "save_check", {"name": "big", "doc": _DOC, "script": too_big})
    assert r.status_code == 400 and "larger than 256 KB" in r.json()["detail"]


def test_at_most_three_check_cards_are_open(agent):
    session = _session("sid-3", MANAGER, "chat-3")
    for i in range(3):
        assert _draw(session, "sid-3", "save_check", {"name": f"c{i}", "doc": _DOC, "script": "echo\n"}).status_code == 200
    r = _draw(session, "sid-3", "save_check", {"name": "c3", "doc": _DOC, "script": "echo\n"})
    assert r.status_code == 409


def test_a_task_run_draws_no_check_card(agent):
    # A task run's chat (its id names the kind) has nobody to press.
    session = _session("sid-run", MANAGER, "task-run-1")
    r = _draw(session, "sid-run", "remove_check", {"name": "lint"})
    assert r.status_code == 403 and r.json()["detail"] == st.NO_PERSON, r.text


def test_the_viewer_cannot_propose_a_door(agent):
    session = _session("sid-v", VIEWER, "chat-v")
    r = _draw(session, "sid-v", "set_outside_people", {"web": True})
    assert r.status_code == 409
    r = _draw(session, "sid-v", "set_tool_limits", {"tools": [{"mcp": "crm", "chats": {"access": "read_only"}}]})
    assert r.status_code == 409 and r.json()["detail"] == "Manager role required for this agent.", r.text


def test_the_detach_card_needs_the_right_to_wire_its_target(agent):
    # The target is a free name: a creator who manages this agent but not the
    # target draws no card that takes a library off it.
    import asyncio

    from api.cards import actions_team
    from auth.providers import UserContext
    from storage.knowledge import db_knowledge_libraries
    agent_store.create_agent("other", "Other", created_by=ADMIN)
    db_knowledge_libraries.promote(AGENT, created_by=ADMIN)
    db_knowledge_libraries.attach(AGENT, "other", writable=False, created_by=ADMIN)
    creator = UserContext(sub=MANAGER, email="m@test.com", name="M", role="creator",
                          agents=[AGENT, "other"], agent_roles={AGENT: "manager", "other": "editor"})
    params = {"source_agent": AGENT, "target_agent": "other", "subdir": "", "_agent": AGENT}
    refusal = asyncio.run(actions_team._detach_check(params, creator))
    assert refusal == "A creator wires a library only to an agent they manage."

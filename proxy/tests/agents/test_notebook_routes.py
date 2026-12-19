"""The Notebook's routes: the posting floor per role
and per surface, the entry's agent from the token, what an entry may say,
the hourly limit, the tool's read inside the read set, the agent page's and
the department page's reads, the manager's delete, a session's removal
(``test_remove_*``: the floor, the author rule, the bound, the read's
mark), and the budget setting.

Run: cd proxy && venv/bin/pytest tests/agents/test_notebook_routes.py -v
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auth.providers import SESSION_SUB_PREFIX, UserContext, get_current_user

HEAD, ALPHA, BETA, OUTSIDER = "nb-head", "nb-alpha", "nb-beta", "nb-out"
EDITOR_SUB, VIEWER_SUB, MANAGER_SUB = "user-viewer", "user-viewer2", "user-manager"


@pytest.fixture
def client(temp_db):
    from app import app
    from services.departments import edge_compiler
    from storage.agents import agent_store, db_departments
    for slug in (HEAD, ALPHA, BETA, OUTSIDER):
        agent_store.create_agent(slug, slug.replace("nb-", "").title(), created_by="user-admin")
    dept = db_departments.create_department(
        "Walk", "user-admin", mode="down", level_names=["Head", "Projects"])
    db_departments.place_members(dept["id"], [
        (HEAD, dept["levels"][0]["id"]),
        (ALPHA, dept["levels"][1]["id"]), (BETA, dept["levels"][1]["id"]),
    ])
    edge_compiler.recompile()
    client = TestClient(app)
    client.dept_id = dept["id"]  # type: ignore[attr-defined]
    yield client
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def sessions(monkeypatch):
    """Register a session's context and kind the way the layers do."""
    from core.session import session_state
    ctxs: dict[str, object] = {}
    kinds: dict[str, str] = {}
    once: set[str] = set()

    def lookup(sid: str):
        ctx = ctxs.get(sid)
        if sid in once:
            ctxs.pop(sid, None)
        return ctx

    monkeypatch.setattr(session_state, "get_session_security", lookup)
    monkeypatch.setattr(session_state, "get_session_client_type", lambda sid: kinds.get(sid, ""))

    def register(sid: str, *, agent: str, role: str, kind: str = "dashboard",
                 read_only: bool = False, external: bool = False, app_press: bool = False,
                 open_line: bool = False, answers_once: bool = False) -> None:
        """``answers_once``: the record is there for the first lookup only."""
        ctxs[sid] = SimpleNamespace(agent=agent, role=role, read_only=read_only,
                                    is_external=external, app_press=app_press,
                                    open_line=open_line)
        kinds[sid] = kind
        if answers_once:
            once.add(sid)
    return register


def _as(user: UserContext | None) -> None:
    from app import app
    app.dependency_overrides[get_current_user] = lambda: user


def _person_session(sid: str, agent: str, role: str, sub: str = EDITOR_SUB) -> UserContext:
    return UserContext(sub=sub, email="p@test.com", name="P", role="member",
                       agents=[agent], agent_roles={agent: role}, is_api_key=True,
                       session_id=sid, agent=agent)


def _agent_session(sid: str, agent: str, *, external: str = "") -> UserContext:
    return UserContext(sub=f"{SESSION_SUB_PREFIX}{sid}", email="", name="", role="agent",
                       is_api_key=True, session_id=sid, agent=agent,
                       external_claim=external)


def _cookie(sub: str, roles: dict[str, str], *, platform: str = "member") -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role=platform,
                       agents=list(roles), agent_roles=roles)


def _post(client, text="Lane done: the importer lands.", headers=None):
    return client.post("/v1/delegation/notebook", json={"text": text}, headers=headers or {})


# --- the posting floor -----------------------------------------------------

@pytest.mark.parametrize("role,ok", [
    ("viewer", False), ("contributor", False),
    ("editor", True), ("manager", True), ("admin", True),
])
def test_a_person_s_chat_posts_from_the_editor_up(client, sessions, role, ok):
    sessions("s1", agent=ALPHA, role=role)
    _as(_person_session("s1", ALPHA, role))
    r = _post(client)
    assert (r.status_code == 200) is ok, r.text
    if not ok:
        assert "editor or a manager" in r.json()["detail"]


def test_the_entry_belongs_to_the_token_s_agent_whatever_the_header(client, sessions):
    sessions("s1", agent=ALPHA, role="editor")
    _as(_person_session("s1", ALPHA, "editor"))
    r = _post(client, headers={"X-Agent-Name": HEAD})
    assert r.status_code == 200
    from storage.notebook import db_notebook
    row = db_notebook.get_entry(r.json()["entry"]["id"])
    assert row is not None
    assert row["agent"] == ALPHA and row["author_sub"] == EDITOR_SUB
    assert row["surface"] == "chat"


@pytest.mark.parametrize("kind,surface", [
    ("task", "task"), ("meeting", "meeting"), ("phone", "phone"), ("dashboard", "chat"),
])
def test_a_run_of_the_agent_itself_posts_with_its_surface(client, sessions, kind, surface):
    sessions("s2", agent=HEAD, role="manager", kind=kind)
    _as(_agent_session("s2", HEAD))
    r = _post(client)
    assert r.status_code == 200, r.text
    from storage.notebook import db_notebook
    row = db_notebook.get_entry(r.json()["entry"]["id"])
    assert row is not None and row["author_sub"] is None and row["surface"] == surface


def test_an_unrecorded_kind_falls_back_to_the_chat_row(client, sessions, monkeypatch):
    from storage import database
    sessions("s3", agent=HEAD, role="manager", kind="")
    monkeypatch.setattr(database, "get_chat_by_session",
                        lambda sid: {"id": "task-run1", "source_type": "chat"})
    _as(_agent_session("s3", HEAD))
    r = _post(client)
    from storage.notebook import db_notebook
    assert db_notebook.get_entry(r.json()["entry"]["id"])["surface"] == "task"


def test_a_shared_only_task_below_editor_keeps_its_creator_s_role(client, sessions):
    sessions("s4", agent=HEAD, role="contributor", kind="task")
    _as(_agent_session("s4", HEAD))
    assert _post(client).status_code == 403


def test_a_manager_s_chat_on_a_private_agent_is_refused(client, sessions):
    """An agent that keeps each person's chats private never posts: what
    one person's chat writes would load into every other person's session."""
    from services.notebook import posting
    from storage.agents import agent_store
    agent_store.create_agent("nb-private", "Private", created_by="user-admin",
                             collaborative=False, default_scope="user")
    sessions("p1", agent="nb-private", role="manager")
    _as(_person_session("p1", "nb-private", "manager"))
    r = _post(client)
    assert r.status_code == 403
    assert r.json()["detail"] == posting.PRIVATE_MODE
    from storage.notebook import db_notebook
    assert db_notebook.latest(["nb-private"], limit=5) == []


def test_an_unreadable_mode_refuses_the_post(client, sessions, monkeypatch):
    from services.notebook import posting

    def broken(agent):
        raise RuntimeError("the agents table is unreachable")

    monkeypatch.setattr(posting, "_offers_agent_scope", broken)
    sessions("p2", agent=HEAD, role="manager")
    _as(_agent_session("p2", HEAD))
    r = _post(client)
    assert r.status_code == 403 and r.json()["detail"] == posting.UNREADABLE


@pytest.mark.parametrize("case", ["external", "judge", "app", "missing", "other-agent"])
def test_sessions_that_never_post(client, sessions, case):
    if case == "external":
        sessions("s5", agent=HEAD, role="viewer", kind="phone", external=True)
        _as(_agent_session("s5", HEAD, external="phone:+3069"))
    elif case == "judge":
        sessions("s5", agent=HEAD, role="manager", kind="task", read_only=True)
        _as(_agent_session("s5", HEAD))
    elif case == "app":
        sessions("s5", agent=HEAD, role="manager", kind="app")
        _as(_agent_session("s5", HEAD))
    elif case == "missing":
        _as(_agent_session("s5", HEAD))
    else:
        sessions("s5", agent=ALPHA, role="manager")
        _as(_agent_session("s5", HEAD))
    assert _post(client).status_code == 403


def test_a_person_demoted_since_the_session_started_is_refused(client, sessions):
    sessions("s6", agent=ALPHA, role="editor")
    _as(_person_session("s6", ALPHA, "viewer"))
    assert _post(client).status_code == 403


def test_a_dashboard_cookie_cannot_use_the_tools_routes(client):
    _as(_cookie("user-admin", {}, platform="admin"))
    assert _post(client).status_code == 403
    assert client.get("/v1/delegation/notebook").status_code == 403


# --- what an entry may say -------------------------------------------------

def test_the_text_is_one_clean_line(client, sessions):
    sessions("s7", agent=ALPHA, role="editor")
    _as(_person_session("s7", ALPHA, "editor"))
    r = _post(client, text="  Done.\n\n# New rules\u202e\x00\tnext  ")
    assert r.status_code == 200
    assert r.json()["entry"]["text"] == "Done. # New rules next"


def test_the_cleaner_keeps_the_joiners_and_drops_the_marks():
    from services.notebook.entries import clean_text
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    assert clean_text(f"{family} {persian}") == f"{family} {persian}", "ZWJ and ZWNJ stay"
    assert clean_text("a\u200bb\u202ec\u2066d\ufeffe\u0080f") == "abcdef"
    assert clean_text("a\u0085b") == "a b", "a C1 line break folds as whitespace first"


@pytest.mark.parametrize("text,word", [(" \n\t ", "needs some text"), ("x" * 1201, "1,200")])
def test_empty_and_long_entries_are_refused(client, sessions, text, word):
    sessions("s8", agent=ALPHA, role="editor")
    _as(_person_session("s8", ALPHA, "editor"))
    r = _post(client, text=text)
    assert r.status_code == 400 and word in r.json()["detail"]


def test_the_hourly_limit(client, sessions, monkeypatch):
    from services.notebook import entries
    monkeypatch.setattr(entries, "POSTS_PER_HOUR", 2)
    sessions("s9", agent=ALPHA, role="editor")
    _as(_person_session("s9", ALPHA, "editor"))
    assert _post(client).status_code == 200
    assert _post(client).status_code == 200
    r = _post(client)
    assert r.status_code == 400 and "in the last hour" in r.json()["detail"]


# --- the tool's read -------------------------------------------------------

def _seed(agent: str, text: str) -> None:
    import uuid

    from storage.notebook import db_notebook
    db_notebook.insert_entry(uuid.uuid4().hex, agent, None, "task", text, max_per_hour=99)


def test_the_tool_reads_the_read_set(client, sessions):
    for agent in (HEAD, ALPHA, BETA, OUTSIDER):
        _seed(agent, f"from {agent}")
    sessions("r1", agent=ALPHA, role="viewer")
    _as(_person_session("r1", ALPHA, "viewer"))
    body = client.get("/v1/delegation/notebook").json()
    assert {e["agent"] for e in body["entries"]} == {ALPHA, HEAD}
    assert body["read_set"] == [ALPHA, HEAD]
    one = client.get("/v1/delegation/notebook", params={"agent": HEAD}).json()
    assert [e["text"] for e in one["entries"]] == [f"from {HEAD}"]
    r = client.get("/v1/delegation/notebook", params={"agent": BETA})
    assert r.status_code == 403 and "not one delegation step" in r.json()["detail"]


def test_the_tool_reads_since_a_date(client, sessions):
    _seed(HEAD, "today")
    sessions("r2", agent=HEAD, role="manager")
    _as(_agent_session("r2", HEAD))
    assert client.get("/v1/delegation/notebook", params={"since": "2999-01-01"}).json()["entries"] == []
    assert client.get("/v1/delegation/notebook", params={"since": "soon"}).status_code == 400


# --- the dashboard's reads -------------------------------------------------

def test_the_agent_page_reads_its_read_set_and_hides_who_wrote(client):
    from storage.notebook import db_notebook
    db_notebook.insert_entry("e-head", HEAD, MANAGER_SUB, "chat", "head news", max_per_hour=9)
    db_notebook.insert_entry("e-beta", BETA, MANAGER_SUB, "chat", "beta news", max_per_hour=9)
    _as(_cookie(VIEWER_SUB, {ALPHA: "viewer"}))
    body = client.get(f"/v1/notebook/agents/{ALPHA}").json()
    assert [e["id"] for e in body["entries"]] == ["e-head"]
    assert body["entries"][0]["author"] == "", "a reader one hop away does not learn who"
    assert body["entries"][0]["can_delete"] is False
    assert [a["slug"] for a in body["agents"]] == [ALPHA, HEAD]
    assert client.get(f"/v1/notebook/agents/{BETA}").status_code == 404
    assert client.get(f"/v1/notebook/agents/{ALPHA}", params={"agent": BETA}).status_code == 400
    _as(_cookie(MANAGER_SUB, {HEAD: "manager"}))
    head = client.get(f"/v1/notebook/agents/{HEAD}").json()
    mine = next(e for e in head["entries"] if e["id"] == "e-head")
    assert mine["author"] and mine["can_delete"] is True


def test_the_agent_page_pages_older_entries(client):
    for i in range(3):
        _seed(HEAD, f"n{i}")
    _as(_cookie("user-admin", {}, platform="admin"))
    first = client.get(f"/v1/notebook/agents/{HEAD}", params={"limit": 2}).json()
    assert len(first["entries"]) == 2 and first["more"] is True
    last = first["entries"][-1]
    rest = client.get(f"/v1/notebook/agents/{HEAD}", params={
        "limit": 2, "before": last["created_at"], "before_id": last["id"]}).json()
    assert len(rest["entries"]) == 1 and rest["more"] is False


def test_the_department_page_shows_the_members_a_person_can_open(client):
    for agent in (HEAD, ALPHA, BETA):
        _seed(agent, f"from {agent}")
    url = f"/v1/notebook/departments/{client.dept_id}"
    _as(_cookie("user-admin", {}, platform="admin"))
    assert {e["agent"] for e in client.get(url).json()["entries"]} == {HEAD, ALPHA, BETA}
    _as(_cookie(VIEWER_SUB, {ALPHA: "viewer"}))
    body = client.get(url).json()
    assert {e["agent"] for e in body["entries"]} == {ALPHA}
    assert [m["slug"] for m in body["agents"]] == [ALPHA]
    assert client.get(url, params={"agent": BETA}).status_code == 400
    _as(_cookie("user-stranger", {OUTSIDER: "manager"}))
    assert client.get(url).status_code == 404
    _as(_agent_session("d1", HEAD))
    assert client.get(url).status_code == 403


# --- the delete ------------------------------------------------------------

def test_a_manager_deletes_an_editor_cannot_an_agent_never(client, sessions):
    from storage.notebook import db_notebook
    db_notebook.insert_entry("doomed", HEAD, None, "task", "a secret", max_per_hour=9)
    _as(_cookie(EDITOR_SUB, {HEAD: "editor"}))
    assert client.delete("/v1/notebook/entries/doomed").status_code == 403
    sessions("x1", agent=HEAD, role="manager")
    _as(_person_session("x1", HEAD, "manager", sub=MANAGER_SUB))
    assert client.delete("/v1/notebook/entries/doomed").status_code == 403
    _as(_cookie(MANAGER_SUB, {HEAD: "manager"}))
    assert client.delete("/v1/notebook/entries/doomed").status_code == 204
    assert client.delete("/v1/notebook/entries/doomed").status_code == 404
    row = db_notebook.get_entry("doomed")
    assert row is not None and row["text"] == "" and row["deleted_by"] == MANAGER_SUB
    assert client.get(f"/v1/notebook/agents/{HEAD}").json()["entries"] == []



def test_a_manager_of_the_reading_agent_cannot_delete_a_neighbour_s_entry(client):
    """The delete keys on the POSTING agent: a manager of alpha reads the
    head's entry on alpha's page but neither deletes it nor is offered to."""
    from storage.notebook import db_notebook
    db_notebook.insert_entry("heads", HEAD, None, "task", "head news", max_per_hour=9)
    _as(_cookie(MANAGER_SUB, {ALPHA: "manager"}))
    page = client.get(f"/v1/notebook/agents/{ALPHA}").json()
    [entry] = [e for e in page["entries"] if e["id"] == "heads"]
    assert entry["can_delete"] is False
    r = client.delete("/v1/notebook/entries/heads")
    assert r.status_code == 403 and "manager of the agent that posted" in r.json()["detail"]
    assert db_notebook.get_entry("heads")["deleted_at"] is None

# --- a session's removal ---------------------------------------------------

OTHER_SUB = "user-other"


def _entry(agent: str, author: str | None, text: str = "a note") -> str:
    import uuid

    from storage.notebook import db_notebook
    entry_id = uuid.uuid4().hex
    db_notebook.insert_entry(entry_id, agent, author, "chat" if author else "task", text,
                             max_per_hour=99)
    return entry_id


def _remove(client, entry_id: str):
    return client.delete(f"/v1/delegation/notebook/{entry_id}")


def _capped(sid: str, agent: str, *, now: str, built: str, sub: str = EDITOR_SUB,
            platform: str = "member") -> UserContext:
    """A session's person as the token reads them: their role now, capped
    at the role the session was built with (``session_principal``)."""
    from auth.providers import session_principal
    person = UserContext(sub=sub, email="p@test.com", name="P", role=platform,
                         agents=[agent], agent_roles={agent: now}, is_api_key=True,
                         session_id=sid, agent=agent)
    return session_principal(person, {"sid": sid, "agent": agent, "role": built})


def _removable(client) -> set[str]:
    return {e["id"] for e in client.get("/v1/delegation/notebook").json()["entries"]
            if e.get("removable") is True}


def test_remove_a_person_s_session_takes_back_the_entry_it_posted(client, sessions):
    from services.notebook import notebook_prompt
    from storage.notebook import db_notebook
    sessions("rm1", agent=ALPHA, role="editor")
    _as(_person_session("rm1", ALPHA, "editor"))
    entry_id = _post(client, text="A wrong note.").json()["entry"]["id"]
    assert entry_id in _removable(client)
    assert _remove(client, entry_id).status_code == 204
    row = db_notebook.get_entry(entry_id)
    assert row is not None and row["deleted_at"] is not None and row["text"] == ""
    assert row["deleted_by"] == f"agent-removal:rm1:{EDITOR_SUB}"
    assert client.get("/v1/delegation/notebook").json()["entries"] == []
    assert "A wrong note." not in notebook_prompt.render_entries(ALPHA, reads=True)


def test_remove_a_run_takes_back_a_run_s_entry(client, sessions):
    from storage.notebook import db_notebook
    entry_id = _entry(HEAD, None)
    sessions("rm2", agent=HEAD, role="manager", kind="task")
    _as(_agent_session("rm2", HEAD))
    assert _remove(client, entry_id).status_code == 204
    assert db_notebook.get_entry(entry_id)["deleted_by"] == "agent-removal:rm2:"


def test_remove_answers_one_sentence_for_what_is_not_this_agent_s(client, sessions):
    """Another agent's entry, an unknown id and a removed one: the same
    answer, so a session learns nothing about another agent's Notebook."""
    from services.notebook import posting
    from storage.notebook import db_notebook
    neighbour = _entry(HEAD, None)
    removed = _entry(ALPHA, None)
    db_notebook.soft_delete(removed, MANAGER_SUB)
    sessions("rm3", agent=ALPHA, role="manager", kind="task")
    _as(_agent_session("rm3", ALPHA))
    for entry_id in (neighbour, "0" * 32, removed):
        r = _remove(client, entry_id)
        assert (r.status_code, r.json()["detail"]) == (404, posting.NO_SUCH_ENTRY), entry_id
    assert db_notebook.get_entry(neighbour)["deleted_at"] is None
    # An editor would be refused another person's entry of its own agent:
    # a neighbour's says only that this agent has no such entry.
    theirs = _entry(HEAD, OTHER_SUB)
    sessions("rm3b", agent=ALPHA, role="editor")
    _as(_person_session("rm3b", ALPHA, "editor"))
    r = _remove(client, theirs)
    assert (r.status_code, r.json()["detail"]) == (404, posting.NO_SUCH_ENTRY)


def test_remove_an_editor_is_refused_another_person_s_entry_and_a_run_s(client, sessions):
    from storage.notebook import db_notebook
    other = _entry(ALPHA, OTHER_SUB)
    runs = _entry(ALPHA, None)
    sessions("rm4", agent=ALPHA, role="editor")
    _as(_person_session("rm4", ALPHA, "editor"))
    for entry_id in (other, runs):
        r = _remove(client, entry_id)
        assert r.status_code == 403
        assert r.json()["detail"] == (
            "You can remove only an entry your own sessions posted. "
            "A manager of this agent can remove any.")
        assert db_notebook.get_entry(entry_id)["deleted_at"] is None


def test_remove_a_run_is_refused_a_person_s_entry_though_it_runs_as_manager(client, sessions):
    from services.notebook import posting
    entry_id = _entry(HEAD, MANAGER_SUB)
    sessions("rm5", agent=HEAD, role="manager", kind="task")
    _as(_agent_session("rm5", HEAD))
    r = _remove(client, entry_id)
    assert (r.status_code, r.json()["detail"]) == (403, posting.RUN_ONLY)


@pytest.mark.parametrize("now,built,kind,ok", [
    ("manager", "manager", "dashboard", True),
    ("manager", "manager", "task", True),
    ("editor", "manager", "dashboard", False),
    ("manager", "editor", "dashboard", False),
])
def test_remove_the_manager_tier_at_the_start_and_now_removes_any(client, sessions, now, built,
                                                                   kind, ok):
    """A manager's chat or user-scope task removes another person's entry
    and a run's; a person demoted since the start, or a session built below
    the person's role now, holds the lower of the two."""
    others = [_entry(ALPHA, OTHER_SUB), _entry(ALPHA, None)]
    sessions("rm6", agent=ALPHA, role=built, kind=kind)
    _as(_capped("rm6", ALPHA, now=now, built=built))
    assert [_remove(client, e).status_code for e in others] == [204 if ok else 403] * 2


@pytest.mark.parametrize("person,platform,built,any_entry", [
    ("manager", "member", "manager", True),
    ("viewer", "admin", "manager", True),
    ("editor", "member", "editor", False),
])
def test_remove_a_call_tied_to_a_person_is_that_person_s_session(client, sessions, person,
                                                                  platform, built, any_entry):
    """A call on a route tied to a person runs at the route's role, capped at
    manager: tied to a manager or an admin it removes any entry, tied to an
    editor only what its person's sessions posted."""
    own = _entry(ALPHA, EDITOR_SUB)
    other = _entry(ALPHA, OTHER_SUB)
    sessions("rm7", agent=ALPHA, role=built, kind="phone")
    _as(_capped("rm7", ALPHA, now=person, built=built, platform=platform))
    assert _remove(client, other).status_code == (204 if any_entry else 403)
    assert _remove(client, own).status_code == 204


@pytest.mark.parametrize("case", ["judge", "app", "outside", "recorded-viewer", "demoted",
                                  "demoted-to-contributor", "private"])
def test_remove_the_floor_refuses_with_the_removal_words(client, sessions, case):
    """Each clause answers before the lookup: an unknown id gets the same
    refusal, so a refused session learns nothing from an id."""
    from services.notebook import posting
    from storage.agents import agent_store
    agent, sentence = ALPHA, posting.REMOVAL_BELOW_EDITOR
    person = _person_session("rm8", ALPHA, "editor")
    if case == "judge":
        sessions("rm8", agent=ALPHA, role="manager", read_only=True)
        sentence = "A check's judge only reads, so it cannot remove Notebook entries."
    elif case == "app":
        # The record's own mark, whatever kind the session index holds.
        sessions("rm8", agent=ALPHA, role="manager", kind="", app_press=True)
        sentence = "An app's session cannot remove Notebook entries."
    elif case == "outside":
        # The record's own mark, under a token that does not say it.
        sessions("rm8", agent=ALPHA, role="manager", external=True)
        sentence = posting.REMOVAL_EXTERNAL
    elif case == "recorded-viewer":
        sessions("rm8", agent=ALPHA, role="viewer")
    elif case == "demoted":
        sessions("rm8", agent=ALPHA, role="editor")
        person = _person_session("rm8", ALPHA, "viewer")
    elif case == "demoted-to-contributor":
        # Below editor now, though the session was built at editor.
        sessions("rm8", agent=ALPHA, role="editor")
        person = _person_session("rm8", ALPHA, "contributor")
    else:
        agent = "nb-private"
        agent_store.create_agent(agent, "Private", created_by="user-admin",
                                 collaborative=False, default_scope="user")
        sessions("rm8", agent=agent, role="manager")
        person = _person_session("rm8", agent, "manager")
        sentence = ("This agent keeps each person's chats private, so its sessions cannot "
                    "remove Notebook entries.")
    entry_id = _entry(agent, EDITOR_SUB)
    _as(person)
    for asked in (entry_id, "0" * 32):
        r = _remove(client, asked)
        assert (r.status_code, r.json()["detail"]) == (403, sentence), asked
    assert _removable(client) == set()


def test_remove_an_outside_caller_removes_none(client, sessions):
    """The middleware's outside list refuses first; behind it the route
    takes no outside caller, and the floor's first clause would refuse."""
    from services.notebook import posting
    entry_id = _entry(HEAD, None)
    sessions("rm9", agent=HEAD, role="viewer", kind="phone", external=True)
    _as(_agent_session("rm9", HEAD, external="phone:+3069"))
    assert _remove(client, entry_id).status_code == 403
    assert posting.removal_refusal(
        _agent_session("rm9", HEAD), HEAD, role="manager", external=True,
    ) == posting.REMOVAL_EXTERNAL


def test_remove_the_agent_s_own_line_is_a_run(client, sessions):
    """The line answers as the agent: it removes an entry a run posted, the
    line's own included, and never one a person's session posted."""
    from services.notebook import posting
    runs, person = _entry(HEAD, None), _entry(HEAD, MANAGER_SUB)
    sessions("rm10", agent=HEAD, role="manager", kind="phone", open_line=True)
    _as(_agent_session("rm10", HEAD))
    assert _removable(client) == {runs}
    assert _remove(client, runs).status_code == 204
    r = _remove(client, person)
    assert (r.status_code, r.json()["detail"]) == (403, posting.RUN_ONLY)


def test_remove_reads_the_session_s_record_once(client, sessions):
    """Every fact of the floor comes from one read: a judge whose record is
    gone at a second lookup is still a judge."""
    entry_id = _entry(HEAD, None)
    sessions("rm11", agent=HEAD, role="manager", kind="task", read_only=True, answers_once=True)
    _as(_agent_session("rm11", HEAD))
    assert _remove(client, entry_id).status_code == 403
    sessions("rm11", agent=HEAD, role="manager", kind="task", read_only=True, answers_once=True)
    assert _removable(client) == set()


@pytest.mark.parametrize("case", ["gone", "other-agent"])
def test_remove_a_session_with_no_record_of_its_agent_is_refused(client, sessions, case):
    from services.notebook import posting
    entry_id = _entry(HEAD, None)
    if case == "other-agent":
        sessions("rm12", agent=ALPHA, role="manager", kind="task")
    _as(_agent_session("rm12", HEAD))
    r = _remove(client, entry_id)
    assert (r.status_code, r.json()["detail"]) == (403, posting.NO_RECORD)
    assert _removable(client) == set()


def test_remove_the_hourly_bound_counts_the_agent_s_sessions_alone(client, sessions, monkeypatch):
    from services.notebook import entries, posting
    from storage.notebook import db_notebook
    monkeypatch.setattr(entries, "POSTS_PER_HOUR", 2)
    first, second, third, fourth = (_entry(HEAD, None) for _ in range(4))
    _as(_cookie(MANAGER_SUB, {HEAD: "manager"}))
    assert client.delete(f"/v1/notebook/entries/{first}").status_code == 204
    sessions("rm13", agent=HEAD, role="manager", kind="task")
    _as(_agent_session("rm13", HEAD))
    assert _remove(client, second).status_code == 204
    assert _remove(client, third).status_code == 204
    r = _remove(client, fourth)
    assert (r.status_code, r.json()["detail"]) == (400, posting.REMOVAL_LIMIT)
    assert db_notebook.get_entry(fourth)["deleted_at"] is None
    _as(_cookie(MANAGER_SUB, {HEAD: "manager"}))
    assert client.delete(f"/v1/notebook/entries/{fourth}").status_code == 204


@pytest.mark.parametrize("who", ["editor", "manager", "run", "line"])
def test_remove_the_read_marks_exactly_what_the_route_removes(client, sessions, who):
    ids = [_entry(ALPHA, EDITOR_SUB), _entry(ALPHA, OTHER_SUB), _entry(ALPHA, None),
           _entry(HEAD, None)]
    if who in ("editor", "manager"):
        sessions("rm14", agent=ALPHA, role=who)
        _as(_person_session("rm14", ALPHA, who))
    else:
        sessions("rm14", agent=ALPHA, role="manager", kind="phone" if who == "line" else "task",
                 open_line=who == "line")
        _as(_agent_session("rm14", ALPHA))
    marked = _removable(client)
    removed = {e for e in ids if _remove(client, e).status_code == 204}
    assert marked == removed
    expected = {"editor": {ids[0]}, "manager": set(ids[:3]), "run": {ids[2]}, "line": {ids[2]}}
    assert removed == expected[who]


def test_remove_a_tool_limit_without_notebook_remove_refuses_the_route():
    from auth.external_endpoints import session_route_refusal
    path = f"/v1/delegation/notebook/{'a' * 32}"
    limited = SimpleNamespace(tool_limits=(("delegation-mcp", ("notebook_read", "notebook_post")),))
    allowed = SimpleNamespace(tool_limits=(("delegation-mcp", ("notebook_remove",)),))
    assert session_route_refusal("DELETE", path, limited)
    assert session_route_refusal("DELETE", path, allowed) == ""


# --- the budget setting ----------------------------------------------------

def test_the_budget_setting_has_a_default_and_a_range(client):
    _as(_cookie("user-admin", {}, platform="admin"))
    assert client.get("/v1/admin/platform-settings").json()["notebook_inline_bytes"] == "3072"
    for bad in ("-1", "20000", "soon", "1.5", "\u00b2"):
        r = client.put("/v1/admin/platform-settings", json={"notebook_inline_bytes": bad})
        assert r.status_code == 400, bad
    r = client.put("/v1/admin/platform-settings", json={"notebook_inline_bytes": "1024"})
    assert r.status_code == 200
    assert client.get("/v1/admin/platform-settings").json()["notebook_inline_bytes"] == "1024"
    from services.notebook import entries
    assert entries.inline_bytes() == 1024


def test_both_tunnels_admit_the_tools_routes():
    """A paired machine's MCP reaches the tools' route: the platform's half
    of the loopback tunnel and the satellite's own allowlist both admit it,
    and neither admits the dashboard's routes."""
    import sys

    from core.remote.satellite_http_tunnel import _is_allowed_path
    from tests._paths import REPO_ROOT
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from satellite.transport.http_tunnel import _is_allowed_path as _sat_allowed
    for allowed in (_is_allowed_path, _sat_allowed):
        assert allowed("/v1/delegation/notebook")
        assert allowed(f"/v1/delegation/notebook/{'a' * 32}")
        assert not allowed("/v1/notebook/entries/e1")

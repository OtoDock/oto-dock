"""Who may act on a stored automation, a run or a Notebook entry
(``auth/automations``): the rule as a table, one row per principal, over
every kind, scope and act.

Each cell of the table is written out, so a clause taken out of the rule, or
put in, fails here by name.

Run: cd proxy && venv/bin/python -m pytest tests/auth/test_automations.py -v
"""

from __future__ import annotations

import dataclasses

import pytest

from auth import automations as am, roles
from auth.automations import (
    NOTEBOOK_ENTRY,
    NOTIFICATION,
    REMOVE,
    RESUME,
    RUN,
    STOP,
    TASK,
    TRIGGER,
    USE,
    Row,
)
from auth.providers import UserContext, capped_principal

AG = "shared-agent"
OTHER = "other-agent"
ME = "user-me"
THEM = "user-them"

KINDS = (TASK, TRIGGER, NOTIFICATION, RUN)
ACTS = (USE, RESUME, STOP)


def _person(role: str = "", **kw) -> UserContext:
    rows = {AG: role} if role else {}
    return UserContext(sub=ME, email="m@t.com", name="Me", role="member",
                       agents=list(rows), agent_roles=rows, **kw)


def _admin(**kw) -> UserContext:
    return UserContext(sub=ME, email="a@t.com", name="Admin", role="admin", **kw)


def _session(role: str = "", agent: str = AG) -> UserContext:
    return _person(role, is_api_key=True, session_id="s-1", agent=agent)


def _nouser(agent: str = AG) -> UserContext:
    return UserContext(sub="session:s-1", email="", name="", role=roles.SERVICE,
                       is_api_key=True, session_id="s-1", agent=agent)


def _external(agent: str = AG) -> UserContext:
    return dataclasses.replace(_nouser(agent), external_claim="phone:+30")


def _master() -> UserContext:
    return UserContext(sub="api-key", email="", name="", role="admin", is_api_key=True)


def _row(kind: str, scope: str, *, mine: bool, agent: str = AG) -> Row:
    """A row of the kind made by the caller, or by somebody else."""
    by = ME if mine else THEM
    if kind == NOTIFICATION and scope == "user":
        return Row("", scope, by, target=by)
    return Row(agent, scope, by, target=agent if kind == NOTIFICATION else "")


def _acts(u: UserContext, kind: str, row: Row, **kw) -> set[str]:
    return {act for act in ACTS if am.may(u, kind, row, act, **kw)}


ALL = set(ACTS)
NONE: set[str] = set()


# ---------------------------------------------------------------------------
# A person at the dashboard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("role", ["viewer", "contributor", "editor", "manager"])
def test_a_persons_own_row_is_theirs_at_every_role(kind, role):
    assert _acts(_person(role), kind, _row(kind, "user", mine=True)) == ALL


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("role", ["", "viewer", "contributor", "editor", "manager"])
def test_another_persons_own_row_is_nobody_elses(kind, role):
    """A manager of the agent included: a run goes as its person."""
    assert _acts(_person(role), kind, _row(kind, "user", mine=False)) == NONE


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("role,mine,theirs", [
    ("", NONE, NONE), ("viewer", NONE, NONE), ("contributor", NONE, NONE),
    ("editor", ALL, NONE), ("manager", ALL, ALL),
])
def test_an_agent_scope_row_is_a_managers_or_the_editors_who_made_it(kind, role, mine, theirs):
    """By the role they hold now: a maker below the editor tier has none."""
    assert _acts(_person(role), kind, _row(kind, "agent", mine=True)) == mine
    assert _acts(_person(role), kind, _row(kind, "agent", mine=False)) == theirs


@pytest.mark.parametrize("kind", [TASK, TRIGGER])
def test_a_row_acts_only_where_its_person_still_reaches_the_agent(kind):
    """Theirs to pause and delete wherever it is."""
    stranger = _person("")
    assert _acts(stranger, kind, _row(kind, "user", mine=True)) == {RESUME, STOP}


def test_a_persons_own_notification_belongs_to_no_agent():
    assert _acts(_person(""), NOTIFICATION, _row(NOTIFICATION, "user", mine=True)) == ALL


# ---------------------------------------------------------------------------
# A platform admin
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_an_admin_never_uses_a_persons_own_row_and_may_stop_it(kind):
    """Pause, resume and delete, or a run's cancel; never run, fire or edit."""
    assert _acts(_admin(), kind, _row(kind, "user", mine=False)) == {RESUME, STOP}


@pytest.mark.parametrize("kind", KINDS)
def test_an_admin_acts_on_every_agent_scope_row(kind):
    assert _acts(_admin(), kind, _row(kind, "agent", mine=False)) == ALL


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("who", ["session", "api-key", "render"])
def test_an_admins_hand_on_a_persons_row_is_the_dashboards_alone(kind, who):
    u = {"session": _admin(is_api_key=True, session_id="s-1", agent=AG),
         "api-key": _admin(api_key_id="key-1"),
         "render": _admin(render_app="app-1")}[who]
    assert _acts(u, kind, _row(kind, "user", mine=False)) == NONE


@pytest.mark.parametrize("kind", KINDS)
def test_an_admin_acting_at_a_cap_is_no_admin(kind):
    """A tied phone line's call: an editor there, a platform member."""
    capped = capped_principal(_admin(is_api_key=True, session_id="s-1", agent=AG), AG, "editor")
    assert _acts(capped, kind, _row(kind, "user", mine=False)) == NONE
    assert _acts(capped, kind, _row(kind, "agent", mine=False)) == NONE
    assert _acts(capped, kind, _row(kind, "agent", mine=True)) == ALL


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", [TASK, TRIGGER, NOTIFICATION])
def test_a_session_acts_on_its_own_agent(kind):
    """A manager's own role on the other agent does not carry there."""
    there = UserContext(sub=ME, email="m@t.com", name="Me", role="member", agents=[AG, OTHER],
                        agent_roles={AG: "manager", OTHER: "manager"},
                        is_api_key=True, session_id="s-1", agent=AG)
    assert _acts(there, kind, _row(kind, "agent", mine=False)) == ALL
    assert _acts(there, kind, _row(kind, "agent", mine=False, agent=OTHER)) == NONE


def test_a_session_changes_a_task_of_a_wired_target_by_the_persons_own_role():
    reach = frozenset({OTHER})
    manager = UserContext(sub=ME, email="m@t.com", name="Me", role="member", agents=[AG, OTHER],
                          agent_roles={AG: "viewer", OTHER: "manager"},
                          is_api_key=True, session_id="s-1", agent=AG)
    row = _row(TASK, "agent", mine=False, agent=OTHER)
    assert _acts(manager, TASK, row, reach=reach) == ALL
    assert _acts(_session("manager"), TASK, row, reach=reach) == NONE
    # The edge is the agent's: no other kind rides it.
    assert _acts(manager, TRIGGER, _row(TRIGGER, "agent", mine=False, agent=OTHER), reach=reach) == NONE


@pytest.mark.parametrize("answer,others", [(am.WIRED_EVERY, ALL), (am.WIRED_MADE, NONE)])
def test_a_session_with_no_person_on_a_wired_agents_tasks(answer, others, monkeypatch):
    """One place says it, and each word is the rule's: every agent-scope
    task there, or the ones its own agent made."""
    monkeypatch.setattr(am, "WIRED_TASKS", answer)
    nobody, wired = _nouser(AG), {OTHER}
    made_here = Row(OTHER, "agent", AG)
    for by in (OTHER, THEM, "api", ""):
        assert _acts(nobody, TASK, Row(OTHER, "agent", by), reach=wired) == others, by
    assert _acts(nobody, TASK, made_here, reach=wired) == ALL
    # What the answer does not touch: a person's own task, an agent it is not
    # wired to, its own agent's tasks, and the other kinds.
    assert _acts(nobody, TASK, Row(OTHER, "user", AG), reach=wired) == NONE
    assert _acts(nobody, TASK, made_here) == NONE
    assert _acts(nobody, TASK, Row(AG, "agent", THEM)) == ALL
    for kind in (TRIGGER, NOTIFICATION):
        assert _acts(nobody, kind, Row(OTHER, "agent", AG, target=OTHER), reach=wired) == NONE
    # A session of no agent made nothing.
    assert _acts(dataclasses.replace(nobody, agent=""), TASK, Row(OTHER, "agent", ""), reach=wired) == others
    # A person's session follows the person's role there.
    person = UserContext(sub=ME, email="m@t.com", name="Me", role="member", agents=[AG, OTHER],
                         agent_roles={AG: "viewer", OTHER: "manager"}, is_api_key=True, session_id="s-1", agent=AG)
    assert _acts(person, TASK, Row(OTHER, "agent", THEM), reach=wired) == ALL


def test_a_session_with_no_person_acts_on_the_tasks_its_own_agent_made_there():
    assert am.WIRED_TASKS == am.WIRED_MADE
    nobody, wired = _nouser(AG), {OTHER}
    assert _acts(nobody, TASK, Row(OTHER, "agent", AG), reach=wired) == ALL
    for by in (OTHER, THEM, ME, "api", "", None):
        assert _acts(nobody, TASK, Row(OTHER, "agent", by), reach=wired) == NONE, by
        assert am.refusal(nobody, TASK, Row(OTHER, "agent", by), USE, reach=wired) == (
            "This session changes another agent's tasks only where its own agent made them. "
            "To change this one, delegate to its agent.")


def test_a_persons_session_cancels_the_run_of_a_worker_it_sent_elsewhere():
    u = UserContext(sub=ME, email="m@t.com", name="Me", role="member", agents=[AG, OTHER],
                    agent_roles={AG: "viewer", OTHER: "editor"},
                    is_api_key=True, session_id="s-1", agent=AG)
    assert am.may(u, RUN, _row(RUN, "agent", mine=True, agent=OTHER), STOP)
    assert not am.may(u, RUN, _row(RUN, "agent", mine=False, agent=OTHER), STOP)


def test_a_persons_session_keeps_their_own_notification():
    """It belongs to no agent: a session on any of them may stop it."""
    assert _acts(_session("viewer"), NOTIFICATION, _row(NOTIFICATION, "user", mine=True)) == ALL


@pytest.mark.parametrize("kind", KINDS)
def test_a_session_with_no_person_acts_on_its_agents_own_rows(kind):
    assert _acts(_nouser(), kind, _row(kind, "agent", mine=False)) == ALL
    for mine in (True, False):
        assert _acts(_nouser(), kind, _row(kind, "user", mine=mine)) == NONE
    assert _acts(_nouser(), kind, _row(kind, "agent", mine=False, agent=OTHER)) == NONE


def test_a_session_with_no_person_cancels_the_run_it_started_on_a_target():
    assert am.may(_nouser(), RUN, Row(OTHER, "agent", AG), STOP)
    assert not am.may(_nouser(), RUN, Row(OTHER, "agent", "user-x"), STOP)
    # Nobody started it, and a session of no agent started nothing.
    assert not am.may(_nouser(""), RUN, Row(OTHER, "agent", ""), STOP)


@pytest.mark.parametrize("kind", KINDS)
def test_a_session_of_no_agent_owns_no_row_of_no_agent(kind):
    assert _acts(_nouser(""), kind, Row("", "agent", THEM)) == NONE


@pytest.mark.parametrize("kind", KINDS)
def test_an_outside_person_changes_nothing(kind):
    for scope in ("user", "agent"):
        assert _acts(_external(), kind, _row(kind, scope, mine=False)) == NONE


@pytest.mark.parametrize("kind", KINDS)
def test_the_master_key_acts_on_every_row(kind):
    for scope in ("user", "agent", "global", "team"):
        assert _acts(_master(), kind, Row(AG, scope, THEM)) == ALL


# ---------------------------------------------------------------------------
# A notification for everyone, one aimed at somebody else, and other scopes
# ---------------------------------------------------------------------------

def test_a_notification_for_everyone_is_an_admins():
    row = Row("", "global", ME)
    assert _acts(_admin(), NOTIFICATION, row) == ALL
    for u in (_person("manager"), _session("manager"), _nouser()):
        assert _acts(u, NOTIFICATION, row) == NONE


def test_a_notification_aimed_at_somebody_else_is_used_by_an_admin():
    """Only an admin aims one at another person, so its maker keeps that
    while they are one, and stops it after."""
    row = Row("", "user", ME, target=THEM)
    assert _acts(_admin(), NOTIFICATION, row) == ALL
    assert _acts(_person("manager"), NOTIFICATION, row) == {STOP}


@pytest.mark.parametrize("role", ["", "viewer", "manager"])
def test_the_person_a_notification_is_aimed_at_stops_it_whoever_made_it(role):
    """Pause, resume and delete, themselves and by their session; fire and
    edit stay its maker's. It is aimed at one person: a row for an agent or
    for everyone is nobody's by that."""
    aimed = Row("", "user", THEM, target=ME)
    for u in (_person(role), _session(role)):
        assert _acts(u, NOTIFICATION, aimed) == {RESUME, STOP}
    assert _acts(_person(role), NOTIFICATION, Row("", "user", THEM, target="user-else")) == NONE
    assert _acts(_person(role), NOTIFICATION, Row(AG, "agent", THEM, target=ME)) == (ALL if role == "manager" else NONE)
    assert _acts(_person(role), NOTIFICATION, Row("", "global", THEM, target=ME)) == NONE
    for u in (_nouser(), _external()):
        assert _acts(u, NOTIFICATION, aimed) == NONE
    # A target that names nobody is nobody's, and no other kind has one.
    assert _acts(dataclasses.replace(_person(role), sub=""), NOTIFICATION, Row("", "user", THEM)) == NONE
    for kind in (TASK, TRIGGER, RUN):
        assert _acts(_person(role), kind, Row(AG, "user", THEM, target=ME)) == NONE


@pytest.mark.parametrize("kind", [TASK, TRIGGER, RUN])
def test_only_a_notification_goes_to_everyone(kind):
    assert _acts(_admin(), kind, Row(AG, "global", ME)) == NONE


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("scope", ["team", "", "service"])
def test_a_scope_nobody_knows_is_refused(kind, scope):
    row = Row(AG, scope, ME, target=AG)
    for u in (_admin(), _person("manager"), _session("manager"), _nouser()):
        assert _acts(u, kind, row) == NONE


@pytest.mark.parametrize("kind", KINDS)
def test_a_row_nobody_made_is_nobodys_own(kind):
    for u in (_person("editor"), dataclasses.replace(_person("editor"), sub="")):
        assert _acts(u, kind, Row(AG, "agent", "")) == NONE
        assert _acts(u, kind, Row("" if kind == NOTIFICATION else AG, "user", "")) == NONE


# ---------------------------------------------------------------------------
# How a stored row is read
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind,scope", [(TASK, "user"), (TRIGGER, "user"), (NOTIFICATION, "user"), (RUN, "agent")])
@pytest.mark.parametrize("stored", [None, "", "missing"])
def test_an_empty_scope_is_a_runs_agent_and_any_other_kinds_person(kind, scope, stored):
    row = {"agent": AG, "created_by": ME, "target": ME}
    if stored != "missing":
        row["scope"] = stored
    assert am.row_of(kind, row).scope == scope


def test_a_notification_keeps_its_agent_in_the_target_and_a_templates_in_the_slug():
    read = lambda **kw: am.row_of(NOTIFICATION, {"created_by": ME, **kw})
    assert read(scope="agent", target=AG, agent_slug=OTHER).agent == AG
    # A template's row names no target.
    seeded = {"community_template_item_slug": "weekly", "agent_slug": AG}
    assert read(scope="agent", target=None, **seeded).agent == AG
    assert read(scope="agent", target=OTHER, **seeded).agent == OTHER
    # Any other row's slug is where it came from.
    for item in (None, ""):
        assert read(scope="agent", target=None, agent_slug=AG, community_template_item_slug=item).agent == ""
    assert read(scope="user", target=ME, **seeded).agent == "" == read(scope="global", target=None, **seeded).agent
    # A person's own names the agent that sent it, and belongs to none.
    own = read(scope="user", target=ME, agent_slug=AG)
    assert own.agent == "" and own.target == ME
    assert read(scope="global", target=None, agent_slug=AG).agent == ""


def test_a_row_with_no_columns_filled_is_nobodys():
    for kind in KINDS:
        row = am.row_of(kind, {"agent": None, "created_by": None, "target": None, "agent_slug": None})
        assert row.agent == "" and row.created_by == ""


# ---------------------------------------------------------------------------
# The words
# ---------------------------------------------------------------------------

def test_every_refusal_is_one_plain_sentence_that_names_the_thing():
    for reason in am._SENTENCES:
        for kind in KINDS:
            said = am.words(reason, kind)
            assert kind in said and said.endswith(".")
            assert not set(";()[]—–") & set(said), said
            assert "mutate" not in said and "scope" not in said.replace("has a scope", "")


@pytest.mark.parametrize("u,kind,row,act,says", [
    (_external(), TASK, Row(AG, "agent", THEM), USE, "An outside person"),
    (_session("manager"), TRIGGER, Row(OTHER, "agent", THEM), USE, "only its own agent's triggers"),
    (_nouser(), TASK, Row(AG, "user", THEM), USE, "acts for no person"),
    (_person("manager"), TASK, Row(AG, "user", THEM), USE, "another person's own"),
    (_person(""), TASK, Row(AG, "user", ME), USE, "no longer have access"),
    (_person(""), NOTIFICATION, Row("", "user", ME, target=THEM), USE, "goes to somebody else"),
    (_person("editor"), RUN, Row(AG, "agent", THEM), STOP, "An editor cancels the runs they started"),
    (_person("editor"), TRIGGER, Row(AG, "agent", THEM), STOP, "An editor changes the triggers they made"),
    (_admin(is_api_key=True, session_id="s-1", agent=AG), TRIGGER, Row(AG, "user", THEM), STOP,
     "An admin can pause, resume or delete it on the admin pages"),
    (_admin(is_api_key=True, session_id="s-1", agent=AG), NOTIFICATION, Row("", "user", THEM, target=THEM), RESUME,
     "An admin can pause, resume or delete it on the admin pages"),
    (_admin(is_api_key=True, session_id="s-1", agent=AG), TASK, Row(AG, "user", THEM), STOP,
     "This task is another person's own. An admin can pause, resume or delete it on the admin pages."),
    (_admin(is_api_key=True, session_id="s-1", agent=AG), TRIGGER, Row(AG, "user", THEM), USE, "Only they can do this"),
    (_admin(is_api_key=True, session_id="s-1", agent=AG), RUN, Row(AG, "user", THEM), STOP, "Only they can do this"),
    (_session("manager"), TRIGGER, Row(AG, "user", THEM), STOP, "Only they can do this"),
    (_person("contributor"), TASK, Row(AG, "agent", ME), USE, "the editor role or above"),
    (_person("manager"), NOTIFICATION, Row("", "global", ME), STOP, "goes to everyone"),
    (_person("manager"), TASK, Row(AG, "team", ME), USE, "does not know"),
])
def test_the_refusal_says_why(u, kind, row, act, says):
    assert says in am.refusal(u, kind, row, act)


# ---------------------------------------------------------------------------
# A Notebook entry (``services/notebook/posting.author_refusal`` asks)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role,removes", [
    ("editor", {"mine"}),
    ("manager", {"mine", "theirs", "a run's"}),
])
def test_a_notebook_entry_is_a_managers_or_its_persons(role, removes):
    rows = {"mine": Row(AG, "agent", ME), "theirs": Row(AG, "agent", THEM),
            "a run's": Row(AG, "agent", "")}
    u = _session(role)
    assert {name for name, row in rows.items() if am.may(u, NOTEBOOK_ENTRY, row, REMOVE)} == removes


def test_a_notebook_entry_s_refusals_read_as_plain_sentences():
    said = {
        am.OUTSIDE: am.refusal(_external(), NOTEBOOK_ENTRY, Row(AG, "agent", THEM), REMOVE),
        am.OTHER_AGENT: am.refusal(_session("manager"), NOTEBOOK_ENTRY, Row(OTHER, "agent", THEM), REMOVE),
        am.EDITOR_OWN: am.refusal(_session("editor"), NOTEBOOK_ENTRY, Row(AG, "agent", THEM), REMOVE),
        am.BELOW_EDITOR: am.refusal(_session("viewer"), NOTEBOOK_ENTRY, Row(AG, "agent", THEM), REMOVE),
    }
    assert said[am.EDITOR_OWN] == ("You can remove only an entry your own sessions posted. "
                                   "A manager of this agent can remove any.")
    for reason, sentence in said.items():
        assert sentence == am.words(reason, NOTEBOOK_ENTRY)
        assert sentence.endswith(".") and "entrys" not in sentence
        assert not set(";()[]—–") & set(sentence), sentence

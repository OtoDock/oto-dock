"""services/checks/documents — the check document: what is
accepted, where it lives, how the index follows the files (a hand edit is
picked up and shown as "file"), the refs, the writes and the deletes.

env TEST_DATABASE_URL=postgresql://otodock:otodock@localhost:5433/otodock_test \
    venv/bin/python -m pytest tests/checks/test_documents.py -q
"""

import json

import pytest

import config
from services.checks import documents as d
from storage import database as task_store
from storage.checks import db_checks
from storage.pg import get_conn

AGENT = "checks-doc-agent"


@pytest.fixture
def tree(temp_db, tmp_path, monkeypatch):
    root = tmp_path / "agents"
    monkeypatch.setattr(config, "AGENTS_DIR", root)
    from storage.agents import agent_store
    agent_store.create_agent(AGENT, "Checks Doc Agent", created_by="alice-sub")
    task_store.upsert_user("alice-sub", "alice@test.com", "Alice", "member")
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", ("alice", "alice-sub"))
        conn.commit()
    (root / AGENT / "users" / "alice" / "workspace").mkdir(parents=True, exist_ok=True)
    return root / AGENT


def _doc(**over):
    doc = {"name": "coding", "description": "Lint and a look",
           "judge": {"rubric": "Is the code sound?"}}
    doc.update(over)
    return doc


def test_validation_accepts_the_shape_and_fills_the_defaults():
    out = d.validate_check_doc(_doc())
    assert out["applies"] == ["chats", "tasks", "delegations"]
    assert out["rounds"] == d.DEFAULT_ROUNDS and out["mandatory"] is False
    assert out["condition"] == {} and out["inputs"] == []
    assert out["judge"]["judge_on"] == "auto" and out["judge"]["timeout"] == d.JUDGE_TIMEOUT_DEFAULT
    assert out["judge"]["mcps"] == [] and out["judge"]["threshold"] is None
    full = d.validate_check_doc(_doc(
        mandatory=True, applies=["chats"], rounds=1, inputs=["knowledge/style.md"],
        condition={"kinds": ["code"], "events": ["commit", "tool:mcp__x__y"], "places": ["git"],
                   "globs": ["workspace/src/**"], "commands": [r"make\s+deploy"]},
        schema={"type": "object", "required": ["ok"]},
        script={"run": "lint.sh", "timeout": 30},
        handler={"app": "review-app", "handler": "judge"},
        judge={"rubric": "r", "engine": "codex-cli", "model": "gpt-5", "threshold": 0.7,
               "mcps": ["file-tools"], "judge_on": "platform", "timeout": 120},
    ))
    assert full["mandatory"] and full["applies"] == ["chats"] and full["rounds"] == 1
    assert full["condition"]["events"] == ["commit", "tool:mcp__x__y"]
    assert full["script"] == {"run": "lint.sh", "timeout": 30}
    assert full["judge"]["threshold"] == 0.7 and full["judge"]["judge_on"] == "platform"
    # A user's own check is never mandatory.
    assert d.validate_check_doc(_doc(mandatory=True), owner="alice")["mandatory"] is False


@pytest.mark.parametrize("bad, words", [
    ({"name": "Bad Name", "judge": {"rubric": "r"}}, "name"),
    ({"name": "x", "extra": 1, "judge": {"rubric": "r"}}, "unknown keys"),
    ({"name": "x"}, "at least one of"),
    ({"name": "x", "applies": ["phone"], "judge": {"rubric": "r"}}, "applies"),
    ({"name": "x", "rounds": 9, "judge": {"rubric": "r"}}, "rounds"),
    ({"name": "x", "condition": {"kinds": ["blob"]}, "judge": {"rubric": "r"}}, "kinds"),
    ({"name": "x", "condition": {"events": ["deploy"]}, "judge": {"rubric": "r"}}, "events"),
    ({"name": "x", "condition": {"commands": ["("]}, "judge": {"rubric": "r"}}, "pattern"),
    # RE2: no backreference, no lookaround, a bounded length — refused at
    # save with RE2's own words.
    ({"name": "x", "condition": {"commands": [r"(a)\1"]}, "judge": {"rubric": "r"}}, "RE2"),
    ({"name": "x", "condition": {"commands": [r"git (?!status)"]}, "judge": {"rubric": "r"}}, "RE2"),
    ({"name": "x", "condition": {"commands": ["a" * 600]}, "judge": {"rubric": "r"}}, "512"),
    ({"name": "x", "condition": {"globs": ["*" * 300]}, "judge": {"rubric": "r"}}, "globs"),
    ({"name": "x", "schema": {"type": "string", "pattern": "^(?=a)"}}, "RE2"),
    ({"name": "x", "schema": {"properties": {"a": {"patternProperties": {"(?<=x)y": {}}}}}}, "RE2"),
    ({"name": "x", "schema": {"patternProperties": {"^a": {}}, "unevaluatedProperties": False}},
     "unevaluatedProperties"),
    ({"name": "x", "inputs": ["../etc/passwd"], "judge": {"rubric": "r"}}, "inputs"),
    ({"name": "x", "inputs": ["/etc/passwd"], "judge": {"rubric": "r"}}, "inputs"),
    ({"name": "x", "script": {"run": "../x.sh"}}, "script.run"),
    ({"name": "x", "script": {"run": "check.json"}}, "script.run"),
    ({"name": "x", "script": {"run": "a.sh", "timeout": 99999}}, "timeout"),
    ({"name": "x", "judge": {"rubric": ""}}, "rubric"),
    ({"name": "x", "judge": {"rubric": "r", "threshold": 2}}, "threshold"),
    ({"name": "x", "judge": {"rubric": "r", "judge_on": "moon"}}, "judge_on"),
    ({"name": "x", "judge": {"rubric": "r", "engine": "gpt"}}, "engine"),
    ({"name": "x", "judge": {"rubric": "r", "timeout": 5}}, "timeout"),
    ({"name": "x", "judge": {"rubric": "r", "mcps": ["file-tools", "memory-mcp"]}}, "never gets memory-mcp"),
    ({"name": "x", "judge": {"rubric": "r", "mcps": ["checks-mcp"]}}, "never gets checks-mcp"),
    ({"name": "x", "schema": {"type": "nothing"}}, "schema"),
    ({"name": "x", "handler": {"app": "A B", "handler": "h"}}, "handler"),
    ({"name": "x", "mandatory": "yes", "judge": {"rubric": "r"}}, "mandatory"),
])
def test_validation_refuses(bad, words):
    with pytest.raises(d.CheckError) as e:
        d.validate_check_doc(bad)
    assert words in str(e.value)


def test_inputs_stay_in_the_trees_the_check_may_name():
    # A person's check names its own tree; an agent check names no one's;
    # a hidden segment (the credential dirs, the CLI state) is never an input.
    mine = d.validate_check_doc(_doc(inputs=["users/alice/notes.md", "knowledge/style.md"]),
                                owner="alice")
    assert mine["inputs"] == ["users/alice/notes.md", "knowledge/style.md"]
    for owner, path in [("alice", "users/bob/workspace/private.md"),
                        ("alice", "users/alice"),
                        ("", "users/alice/notes.md"),
                        ("alice", "users/alice/.credentials/github.json"),
                        ("", "knowledge/.credentials/token.json"),
                        ("", "workspace/repo/.git/config")]:
        with pytest.raises(d.CheckError) as e:
            d.validate_check_doc(_doc(inputs=[path]), owner=owner)
        assert "inputs" in str(e.value), (owner, path)


def test_write_load_index_and_hand_edit(tree):
    it = d.write_check(AGENT, "", _doc(script={"run": "lint.sh"}), "#!/bin/sh\necho ok\n",
                       updated_by="alice-sub")
    folder = tree / "config" / "checks" / "coding"
    assert (folder / "check.json").is_file() and (folder / "lint.sh").is_file()
    assert it.ref == "agent:coding" and it.script_sha256 and not it.problems
    row = db_checks.get_index(AGENT, "", "coding")
    assert row["updated_by"] == "alice-sub" and row["doc_sha256"] == it.doc_sha256
    assert row["script_sha256"] == it.script_sha256
    # The config repo tracks it.
    from services.infra import git_writer
    assert any(row["subject"].startswith("checks:") for row in git_writer.log(tree / "config"))
    # A hand edit: the index follows the file and says so.
    doc = json.loads((folder / "check.json").read_text())
    doc["description"] = "edited by hand"
    (folder / "check.json").write_text(json.dumps(doc))
    items = d.load_checks(AGENT, "")
    assert items[0].doc["description"] == "edited by hand"
    assert db_checks.get_index(AGENT, "", "coding")["updated_by"] == "file"
    # A broken hand edit is listed with its problem and the row is kept.
    (folder / "check.json").write_text("{not json")
    items = d.load_checks(AGENT, "")
    assert items[0].problems and db_checks.get_index(AGENT, "", "coding") is not None
    assert d.resolve_ref(AGENT, "coding", "alice") is None
    # Removing the folder drops the row.
    assert d.delete_check(AGENT, "", "coding")
    assert d.load_checks(AGENT, "") == [] and db_checks.get_index(AGENT, "", "coding") is None
    assert not d.delete_check(AGENT, "", "coding")


def test_a_folder_missing_once_keeps_its_row(tree):
    # A rename window (a sync writing temp-and-rename) must not drop the row
    # and re-add it as "file": the drop needs two loads in a row.
    d.write_check(AGENT, "", _doc(name="tone"), None, updated_by="alice-sub")
    folder = tree / "config" / "checks" / "tone"
    aside = tree / "config" / "tone-aside"
    folder.rename(aside)
    assert d.load_checks(AGENT, "") == []
    assert db_checks.get_index(AGENT, "", "tone")["updated_by"] == "alice-sub"
    aside.rename(folder)
    items = d.load_checks(AGENT, "")
    assert [it.name for it in items] == ["tone"]
    assert db_checks.get_index(AGENT, "", "tone")["updated_by"] == "alice-sub"
    # Gone for two loads: dropped.
    folder.rename(aside)
    d.load_checks(AGENT, "")
    d.load_checks(AGENT, "")
    assert db_checks.get_index(AGENT, "", "tone") is None


def test_a_script_section_needs_its_file(tree):
    with pytest.raises(d.CheckError) as e:
        d.write_check(AGENT, "", _doc(script={"run": "lint.sh"}), None, updated_by="alice-sub")
    assert "Send its text" in str(e.value)
    with pytest.raises(d.CheckError):
        d.write_check(AGENT, "", _doc(), "echo", updated_by="alice-sub")  # text without a section


def test_a_users_own_checks_and_the_refs(tree):
    d.write_check(AGENT, "", _doc(name="coding", mandatory=True), None, updated_by="alice-sub")
    mine = d.write_check(AGENT, "alice", _doc(name="tone", mandatory=True), None, updated_by="alice-sub")
    assert mine.ref == "user:tone" and mine.mandatory is False
    assert (tree / "users" / "alice" / "checks" / "tone" / "check.json").is_file()
    assert d.resolve_ref(AGENT, "agent:coding", "alice").ref == "agent:coding"
    assert d.resolve_ref(AGENT, "user:tone", "alice").ref == "user:tone"
    assert d.resolve_ref(AGENT, "tone", "alice").ref == "user:tone"
    assert d.resolve_ref(AGENT, "user:tone", "bob") is None
    assert d.resolve_ref(AGENT, "user:coding", "alice") is None
    assert d.resolve_ref(AGENT, "coding", "") .ref == "agent:coding"
    assert [r["name"] for r in db_checks.list_index(AGENT)] == ["coding", "tone"]
    assert d.describe(mine)["sections"] == ["judge"]


def test_the_name_in_the_document_must_be_the_folders(tree):
    folder = tree / "config" / "checks" / "other"
    folder.mkdir(parents=True)
    (folder / "check.json").write_text(json.dumps(_doc(name="coding")))
    items = d.load_checks(AGENT, "")
    assert items[0].name == "other" and "not the folder's" in items[0].problems[0]


def test_symlinked_and_odd_folders_are_ignored(tree):
    root = tree / "config" / "checks"
    (root / "Bad Name").mkdir(parents=True)
    (root / "Bad Name" / "check.json").write_text("{}")
    real = tree / "workspace" / "elsewhere"
    real.mkdir(parents=True)
    (real / "check.json").write_text(json.dumps(_doc(name="linked")))
    (root / "linked").symlink_to(real)
    assert d.load_checks(AGENT, "") == []
    # By name too (a ref, an attach), and nothing is written through it.
    assert d.resolve_ref(AGENT, "agent:linked", "") is None
    with pytest.raises(d.CheckError):
        d.write_check(AGENT, "", _doc(name="linked", description="rewritten"), None, updated_by="x")
    assert json.loads((real / "check.json").read_text())["description"] == "Lint and a look"


def test_a_judge_engine_the_agent_does_not_enable_is_refused(tree):
    """F67: a check's judge runs only on an engine and model the judged
    agent has enabled (the rule a delegated worker's override meets)."""
    from storage.agents import agent_store
    paths = agent_store.get_agent(AGENT).get("execution_path")
    other = "codex-cli" if paths != "codex-cli" else "claude-code-cli"
    with pytest.raises(d.CheckError, match="is not turned on"):
        d.write_check(AGENT, "alice", _doc(name="judged", judge={"rubric": "r", "engine": other}),
                      None, updated_by="alice-sub")
    ok = d.write_check(AGENT, "alice", _doc(name="judged", judge={"rubric": "r", "engine": paths}),
                       None, updated_by="alice-sub")
    assert ok.doc["judge"]["engine"] == paths
    assert d.judge_envelope_problem(AGENT, {"rubric": "r"}) is None
    assert "is not turned on" in d.judge_envelope_problem(AGENT, {"engine": other})


def test_a_judge_model_the_agent_does_not_offer_is_refused(tree, monkeypatch):
    from storage.billing import subscription_store
    monkeypatch.setattr(subscription_store, "list_models",
                        lambda layer=None: [{"model_id": "m-enabled", "enabled": True},
                                      {"model_id": "m-off", "enabled": False}])
    assert d.judge_envelope_problem(AGENT, {"model": "m-enabled"}) is None
    assert "not available" in d.judge_envelope_problem(AGENT, {"model": "m-off"})
    assert "not available" in d.judge_envelope_problem(AGENT, {"model": "any-model"})


# ── links a session plants in a check's tree (safe_fs) ──────────────────────


def test_a_link_at_a_checks_file_is_replaced_never_written_through(tree):
    d.write_check(AGENT, "", _doc(script={"run": "lint.sh"}), "echo one\n", updated_by="alice-sub")
    folder = tree / "config" / "checks" / "coding"
    victims = {}
    for name in ("check.json", "lint.sh"):
        victim = tree / "workspace" / f"victim-{name}"
        victim.parent.mkdir(parents=True, exist_ok=True)
        victim.write_text("keep")
        (folder / name).unlink()
        (folder / name).symlink_to(victim)
        victims[name] = victim
    it = d.write_check(AGENT, "", _doc(script={"run": "lint.sh"}, description="again"), "echo two\n",
                       updated_by="alice-sub")
    assert it.doc["description"] == "again" and not it.problems
    for name, victim in victims.items():
        assert victim.read_text() == "keep"
        assert not (folder / name).is_symlink()
    # A person's own check, the same.
    d.write_check(AGENT, "alice", _doc(name="tone"), None, updated_by="alice-sub")
    mine = tree / "users" / "alice" / "checks" / "tone" / "check.json"
    mine.unlink()
    mine.symlink_to(victims["check.json"])
    d.write_check(AGENT, "alice", _doc(name="tone", description="mine"), None, updated_by="alice-sub")
    assert victims["check.json"].read_text() == "keep" and not mine.is_symlink()


def test_a_dangling_link_at_a_checks_file_creates_nothing_elsewhere(tree):
    folder = tree / "config" / "checks" / "coding"
    folder.mkdir(parents=True)
    away = tree / "workspace" / "made-here.json"
    (folder / "check.json").symlink_to(away)
    d.write_check(AGENT, "", _doc(), None, updated_by="alice-sub")
    assert not away.exists() and (folder / "check.json").is_file()


def test_a_linked_checks_tree_is_neither_written_nor_removed_through(tree):
    elsewhere = tree / "workspace" / "elsewhere"
    (elsewhere / "coding").mkdir(parents=True)
    (elsewhere / "coding" / "check.json").write_text(json.dumps(_doc()))
    (tree / "config").mkdir(exist_ok=True)
    (tree / "config" / "checks").symlink_to(elsewhere)
    with pytest.raises(d.CheckError) as e:
        d.write_check(AGENT, "", _doc(name="tone"), None, updated_by="alice-sub")
    assert "link" in str(e.value)
    assert not (elsewhere / "tone").exists()
    db_checks.upsert_index(AGENT, "", "coding", _doc(), doc_sha256="x", script_sha256="", updated_by="alice-sub")
    with pytest.raises(d.CheckError):
        d.delete_check(AGENT, "", "coding")
    assert (elsewhere / "coding" / "check.json").is_file()
    assert db_checks.get_index(AGENT, "", "coding") is None
    # A person's own tree, the same.
    (tree / "users" / "alice" / "checks").symlink_to(elsewhere)
    with pytest.raises(d.CheckError):
        d.delete_check(AGENT, "alice", "coding")
    assert (elsewhere / "coding" / "check.json").is_file()


def test_a_link_at_a_checks_name_is_removed_and_its_target_kept(tree):
    elsewhere = tree / "workspace" / "elsewhere"
    elsewhere.mkdir(parents=True)
    (elsewhere / "check.json").write_text(json.dumps(_doc()))
    (tree / "config" / "checks").mkdir(parents=True)
    (tree / "config" / "checks" / "coding").symlink_to(elsewhere)
    assert d.delete_check(AGENT, "", "coding")
    assert not (tree / "config" / "checks" / "coding").is_symlink()
    assert (elsewhere / "check.json").is_file()


def test_a_linked_document_or_script_is_never_read(tree):
    d.write_check(AGENT, "", _doc(script={"run": "lint.sh"}), "echo one\n", updated_by="alice-sub")
    folder = tree / "config" / "checks" / "coding"
    other = tree / "workspace" / "other.sh"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("echo other\n")
    (folder / "lint.sh").unlink()
    (folder / "lint.sh").symlink_to(other)
    [it] = d.load_checks(AGENT, "")
    assert it.script_sha256 == "" and "missing" in it.problems[0]
    doc = tree / "workspace" / "doc.json"
    doc.write_text(json.dumps(_doc(description="from elsewhere")))
    (folder / "check.json").unlink()
    (folder / "check.json").symlink_to(doc)
    assert d.load_check(AGENT, "", "coding") is None


def test_a_pipe_at_a_checks_files_is_never_waited_on(tree):
    import os
    folder = tree / "config" / "checks" / "coding"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "check.json")
    assert d.load_check(AGENT, "", "coding") is None
    (folder / "check.json").unlink()
    (folder / "check.json").write_text(json.dumps(_doc(script={"run": "lint.sh"})))
    os.mkfifo(folder / "lint.sh")
    [it] = d.load_checks(AGENT, "")
    assert it.problems and it.script_sha256 == ""


def test_the_fan_out_pushes_the_checks_own_files_only(tree, monkeypatch):
    import asyncio

    from services.infra import file_bookkeeping
    d.write_check(AGENT, "", _doc(), None, updated_by="alice-sub")
    folder = tree / "config" / "checks" / "coding"
    other = tree / "workspace" / "notes.md"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("notes")
    (folder / "extra.md").symlink_to(other)
    pushed = []

    async def _push(agent, rel, path, writer=None):
        pushed.append(rel)
    monkeypatch.setattr(file_bookkeeping, "push_file_write", _push)
    asyncio.run(d.fan_out(AGENT, "", "coding"))
    assert pushed == ["config/checks/coding/check.json"]


def test_a_document_whose_file_is_large_but_whose_text_is_in_the_rule_loads(tree):
    # The rule measures the document, not the file's spacing: one saved
    # indented, or hand-edited with room, still loads.
    d.write_check(AGENT, "", _doc(), None, updated_by="alice-sub")
    path = tree / "config" / "checks" / "coding" / "check.json"
    path.write_text(json.dumps(_doc(description="spaced"), indent=20000))
    assert path.stat().st_size > d.MAX_DOC_BYTES
    [it] = d.load_checks(AGENT, "")
    assert not it.problems and it.doc["description"] == "spaced"


# An agent's folder may itself be a link the install's operator made
# (core/agent_folder.py): a check's files are reached through that one link
# and through none below it.


@pytest.fixture
def linked_tree(tree, tmp_path):
    """The agent's folder moved outside the stand-in agents folder, a link
    at its name: answers the agent's folder as named."""
    real = tmp_path / "disk2" / AGENT
    real.parent.mkdir()
    tree.rename(real)
    tree.symlink_to(real)
    return tree


def test_a_linked_agents_check_is_written_loaded_and_run(linked_tree):
    from services.checks.kinds import script_kind
    d.write_check(AGENT, "", _doc(script={"run": "lint.sh"}), "echo one\n", updated_by="alice-sub")
    assert (linked_tree.resolve() / "config" / "checks" / "coding" / "check.json").is_file()
    [it] = d.load_checks(AGENT, "")
    assert it.name == "coding" and not it.problems and it.script_sha256
    assert script_kind._read_script(d.load_check(AGENT, "", "coding"))[0] == b"echo one\n"


def test_a_linked_agents_check_is_fanned_out_and_deleted(linked_tree, monkeypatch):
    import asyncio

    from services.infra import file_bookkeeping
    d.write_check(AGENT, "", _doc(), None, updated_by="alice-sub")
    pushed = []

    async def _push(agent, rel, path, writer=None):
        pushed.append(rel)
    monkeypatch.setattr(file_bookkeeping, "push_file_write", _push)
    asyncio.run(d.fan_out(AGENT, "", "coding"))
    assert pushed == ["config/checks/coding/check.json"]
    assert d.delete_check(AGENT, "", "coding")
    assert not (linked_tree.resolve() / "config" / "checks" / "coding").exists()


def test_a_link_below_a_linked_agents_folder_is_still_refused(linked_tree, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "coding").mkdir(parents=True)
    (elsewhere / "coding" / "check.json").write_text(json.dumps(_doc()))
    (linked_tree / "config").mkdir(exist_ok=True)
    (linked_tree / "config" / "checks").symlink_to(elsewhere)
    with pytest.raises(d.CheckError) as e:
        d.write_check(AGENT, "", _doc(name="tone"), None, updated_by="alice-sub")
    assert "link" in str(e.value)
    assert d.load_checks(AGENT, "") == [] and d.load_check(AGENT, "", "coding") is None
    with pytest.raises(d.CheckError):
        d.delete_check(AGENT, "", "coding")
    assert sorted(p.name for p in elsewhere.iterdir()) == ["coding"]
    assert (elsewhere / "coding" / "check.json").is_file()


# A mandatory check is never switched off by taking its whole checks folder
# away: gone, a file in its place or a link in its place, it comes
# back as a held item, as when only its own folder goes.


def _write_mandatory():
    it = d.write_check(AGENT, "", _doc(mandatory=True), None, updated_by="alice-sub")
    assert it.mandatory and (db_checks.get_index(AGENT, "", "coding") or {}).get("mandatory")


def _held_after_two_loads():
    d.load_checks(AGENT, "")
    return [it.name for it in d.load_checks(AGENT, "") if it.held]


@pytest.mark.parametrize("what", ["own-folder-gone", "checks-folder-gone", "a-file", "a-link"])
def test_a_mandatory_check_is_held_when_its_folder_or_the_checks_folder_goes(tree, tmp_path, what):
    _write_mandatory()
    checks = tree / "config" / "checks"
    if what == "own-folder-gone":
        (checks / "coding").rename(tree / "config" / "aside")
    else:
        checks.rename(tree / "config" / "checks-aside")
        if what == "a-file":
            checks.write_text("x")
        elif what == "a-link":
            (tmp_path / "empty").mkdir()
            checks.symlink_to(tmp_path / "empty")
    assert _held_after_two_loads() == ["coding"]


def test_checks_load_when_the_agents_folder_and_the_agents_own_folder_are_links(temp_db, tmp_path, monkeypatch):
    agent = "checks-linked-agents"
    real_agents = tmp_path / "vol" / "agents"
    real_agents.mkdir(parents=True)
    agents = tmp_path / "agents"
    agents.symlink_to(real_agents)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    from storage.agents import agent_store
    agent_store.create_agent(agent, "Checks Linked Agents", created_by="alice-sub")
    (agents / agent / "config").mkdir(parents=True, exist_ok=True)
    d.write_check(agent, "", _doc(), None, updated_by="alice-sub")
    assert [it.name for it in d.load_checks(agent, "")] == ["coding"]
    real = tmp_path / "disk2" / agent
    real.parent.mkdir()
    (real_agents / agent).rename(real)
    (real_agents / agent).symlink_to(real)
    assert [it.name for it in d.load_checks(agent, "")] == ["coding"]
    d.write_check(agent, "", _doc(name="tone"), None, updated_by="alice-sub")
    assert sorted(it.name for it in d.load_checks(agent, "")) == ["coding", "tone"]


# The agent's folder away (a linked agent whose disk is not there) or the
# checks folder that cannot be read is not "every check removed": the rows
# stay, and a mandatory check is held from the first such load.


def test_the_rows_stay_while_the_agents_folder_is_away(linked_tree):
    d.write_check(AGENT, "", _doc(name="tone"), None, updated_by="alice-sub")
    _write_mandatory()
    real = linked_tree.resolve()
    real.rename(real.with_name("away"))
    try:
        first = d.load_checks(AGENT, "")
        assert [it.name for it in first if it.held] == ["coding"]
        d.load_checks(AGENT, "")
        d.load_checks(AGENT, "")
        assert db_checks.get_index(AGENT, "", "tone")["updated_by"] == "alice-sub"
        assert db_checks.get_index(AGENT, "", "coding")
    finally:
        real.with_name("away").rename(real)
    assert sorted(it.name for it in d.load_checks(AGENT, "")) == ["coding", "tone"]


def test_the_rows_stay_while_the_checks_folder_cannot_be_read(tree):
    import os
    d.write_check(AGENT, "", _doc(name="tone"), None, updated_by="alice-sub")
    checks = tree / "config" / "checks"
    os.chmod(checks, 0)
    try:
        d.load_checks(AGENT, "")
        d.load_checks(AGENT, "")
        assert db_checks.get_index(AGENT, "", "tone")["updated_by"] == "alice-sub"
    finally:
        os.chmod(checks, 0o755)


def test_a_document_that_cannot_be_read_keeps_its_row(tree):
    import os
    d.write_check(AGENT, "", _doc(name="tone"), None, updated_by="alice-sub")
    doc = tree / "config" / "checks" / "tone" / "check.json"
    os.chmod(doc, 0)
    try:
        items = d.load_checks(AGENT, "")
        d.load_checks(AGENT, "")
        assert [it.name for it in items] == ["tone"] and items[0].problems
        assert db_checks.get_index(AGENT, "", "tone")["updated_by"] == "alice-sub"
    finally:
        os.chmod(doc, 0o644)


OUTSIDE = {"type": "object", "properties": {"id": {"$ref": "https://example.invalid/id.json"}}}


def test_a_schema_that_refers_outside_the_check_is_refused(tree, tmp_path):
    # At a save and at a template's load, one sentence; a reference inside
    # the document, and a "$ref" key that is an instance's data, are kept.
    from services.community.community_agent_template_store import (
        TemplateValidationError,
        load_template_from_dir,
    )
    from tests.mcp.test_community_agent_installer import _write_template
    for schema in (OUTSIDE, {"$dynamicRef": "other.json#meta"}, {"items": {"$ref": "id.json"}}):
        with pytest.raises(d.CheckError) as e:
            d.write_check(AGENT, "", _doc(name="shape", schema=schema), None, updated_by="alice-sub")
        assert "may only point inside its own file" in str(e.value), schema
    assert not (tree / "config" / "checks" / "shape").exists()
    for schema in ({"$defs": {"id": {"type": "string"}}, "properties": {"id": {"$ref": "#/$defs/id"}}},
                   {"enum": [{"$ref": "https://example.invalid/data.json"}]}):
        assert not d.write_check(AGENT, "", _doc(name="shape", schema=schema), None,
                                 updated_by="alice-sub").problems
    tdir = _write_template(tmp_path / "template", checks={"shape": {"name": "shape", "schema": OUTSIDE}})
    with pytest.raises(TemplateValidationError, match="may only point inside its own file"):
        load_template_from_dir(tdir)


def test_a_schema_check_asks_for_nothing_outside_its_document(monkeypatch):
    # A check stored before the save refused such a schema judges with no
    # request for another document; a reference inside it still resolves.
    import asyncio
    import urllib.request

    import referencing.exceptions

    from services.checks.kinds import schema_kind
    asked: list = []

    def opener(*args, **kwargs):
        asked.append(args)
        raise OSError("this test answers no address")
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    stored = d.CheckDoc(agent=AGENT, owner="", name="shape", doc={"name": "shape", "schema": OUTSIDE},
                        folder=None, doc_sha256="")
    with pytest.raises(referencing.exceptions.Unresolvable):
        asyncio.run(schema_kind.run(stored, None, {"result": '```json\n{"id": "x"}\n```'}, round_no=1))
    assert asked == []
    inside = d.CheckDoc(agent=AGENT, owner="", name="shape", folder=None, doc_sha256="", doc={
        "name": "shape", "schema": {"$defs": {"id": {"type": "string"}}, "properties": {"id": {"$ref": "#/$defs/id"}}}})
    run = lambda answer: asyncio.run(schema_kind.run(inside, None, {"result": answer}, round_no=1))
    assert run('```json\n{"id": "x"}\n```').status == "pass"
    assert run('```json\n{"id": 1}\n```').status == "fail"


@pytest.mark.parametrize("keyword", ["default", "enum", "const", "examples"])
def test_a_schema_refers_only_to_its_own_document_under_any_property_name(tree, keyword):
    # A property or a definition may be named like a keyword whose value is
    # data; its value is still a schema.
    for schema in ({"type": "object", "properties": {keyword: {"$ref": "https://example.invalid/id.json"}}},
                   {"$defs": {keyword: {"$ref": "other.json"}}, "properties": {"id": {"$ref": f"#/$defs/{keyword}"}}}):
        with pytest.raises(d.CheckError) as e:
            d.write_check(AGENT, "", _doc(name="shape", schema=schema), None, updated_by="alice-sub")
        assert "may only point inside its own file" in str(e.value), schema


def test_what_a_check_runs_reads_in_the_check_cards_sentences(monkeypatch):
    """One owner: the card that saves a check and every offer of one (the
    Checks page, the install, update and department dialogs) say what it
    runs in the same sentences, with no semicolon and no bracket."""
    from types import SimpleNamespace

    from services.checks import words
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_manifest",
                        lambda n: SimpleNamespace(name=n, label="File Tools") if n == "file-tools" else None)
    doc = {"script": {"run": "lint.sh"}, "handler": {"app": "board", "handler": "judge"},
           "judge": {"rubric": "r", "mcps": ["file-tools", "crm"]}, "schema": {"type": "object"},
           "applies": ["chats", "tasks"]}
    said = words.check_words(words.summary_of(doc))
    assert said == ("Its script runs in each chat or task it checks, on that chat's files. It has a manager's role at "
                    "most. It wakes the app \"board\" with the work. Its judge may use File Tools and \"crm\". It checks "
                    "that the answer has the right form. It applies to chats and tasks only.")
    assert ";" not in said and "(" not in said
    assert words.check_words({"sections": ["judge"], "applies": ["chats", "tasks", "delegations"]}) == words.JUDGE_LINE

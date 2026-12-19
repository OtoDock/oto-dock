"""A Docker tool's declared files (``services/mcp/result_files.land``): the
platform gives a tool's hidden file its name, as the session of the call or as
the job's wake will run, judged by the path rule at the moment of the save."""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest

from auth.security_context import SecurityContext
from services.infra import safe_fs
from services.mcp import result_files as rf
from services.tool_jobs import jobs as jobs_mod

AGENT = "film-studio"
TEMP = ".launch.mp4.3f9c0a1b2c3d.partial"
TAG = "3f9c0a1b2c3d"


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """An agents folder of the agent's own, a hidden render beside its name,
    and every after-write step recorded."""
    import config
    root = tmp_path / "agents"
    videos = root / AGENT / "users" / "ana" / "workspace" / "videos"
    videos.mkdir(parents=True)
    (root / AGENT / "knowledge").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", root)
    written: list[tuple] = []

    async def after(agent, rel, *, session_id="", hand=True):
        written.append((agent, rel, session_id))
        return True
    monkeypatch.setattr(rf, "_after_written", after)
    (videos / TEMP).write_bytes(b"render bytes")
    return {"root": root, "videos": videos, "written": written}


def _ctx(role: str = "member", **kw) -> SecurityContext:
    return SecurityContext(role=role, username="ana", agent=AGENT, is_admin_agent=False, **kw)


def _entry(name: str = "launch.mp4", staged: str = TEMP, folder: str = "users/ana/workspace/videos") -> dict:
    return {"path": f"{AGENT}/{folder}/{name}", "staged": f"{AGENT}/{folder}/{staged}"}


def _land(entries, ctx, **kw):
    return asyncio.run(rf._land(entries, ctx, agent=AGENT, session_id="s1", who="Ana", **kw))


def test_a_declared_file_gets_its_name_and_keeps_its_bytes(tree):
    before = os.stat(tree["videos"] / TEMP)
    saved, sentences = _land([_entry()], _ctx())
    after = os.stat(tree["videos"] / "launch.mp4")
    assert saved == [f"{AGENT}/users/ana/workspace/videos/launch.mp4"] and sentences == []
    assert after.st_ino == before.st_ino and not (tree["videos"] / TEMP).exists()
    assert tree["written"] == [(AGENT, "users/ana/workspace/videos/launch.mp4", "s1")]


def test_a_file_the_person_had_at_that_name_is_replaced(tree):
    (tree["videos"] / "launch.mp4").write_bytes(b"old cut")
    saved, _ = _land([_entry()], _ctx())
    assert saved and (tree["videos"] / "launch.mp4").read_bytes() == b"render bytes"


@pytest.mark.parametrize("entry", [
    {"path": f"{AGENT}/users/ana/workspace/videos/launch.mp4", "staged": f"{AGENT}/users/ana/workspace/videos/launch.mp4"},
    {"path": f"other-agent/users/ana/workspace/videos/launch.mp4", "staged": f"other-agent/users/ana/workspace/videos/{TEMP}"},
    {"path": f"{AGENT}/users/ana/workspace/launch.mp4", "staged": f"{AGENT}/users/ana/workspace/videos/{TEMP}"},
    {"path": f"{AGENT}/users/ana/workspace/videos/launch.mp4", "staged": f"{AGENT}/users/ana/workspace/videos/keep.txt"},
    {"path": f"{AGENT}/../ana/launch.mp4", "staged": f"{AGENT}/../ana/{TEMP}"},
    "not an entry",
])
def test_a_declaration_that_breaks_the_shape_rule_removes_nothing(tree, entry):
    (tree["videos"] / "launch.mp4").write_bytes(b"the person's own file")
    (tree["videos"] / "keep.txt").write_bytes(b"keep")
    saved, sentences = _land([entry], None, why=jobs_mod.SAVE_NO_AGENT)
    assert saved == [] and len(sentences) == 1 and "did not leave it where it said" in sentences[0]
    assert (tree["videos"] / "launch.mp4").read_bytes() == b"the person's own file"
    assert (tree["videos"] / "keep.txt").exists() and (tree["videos"] / TEMP).exists()


def test_a_person_removed_before_the_save_gets_no_file(tree):
    saved, sentences = _land([_entry()], None, why=jobs_mod.SAVE_NO_AGENT)
    assert saved == [] and sentences == ["The file launch.mp4 was not saved, because Ana no longer has this agent."]
    assert not (tree["videos"] / TEMP).exists() and not (tree["videos"] / "launch.mp4").exists()


def test_a_file_where_the_person_may_not_write_now_is_refused(tree):
    (tree["root"] / AGENT / "knowledge" / TEMP).write_bytes(b"render bytes")
    saved, sentences = _land([_entry(folder="knowledge")], _ctx("member"))
    assert saved == []
    assert sentences == ["The file launch.mp4 was not saved, because Ana may not save files in that place now."]
    assert not (tree["root"] / AGENT / "knowledge" / TEMP).exists()


def test_a_file_in_knowledge_is_saved_for_a_person_who_may_write_there(tree):
    (tree["root"] / AGENT / "knowledge" / TEMP).write_bytes(b"render bytes")
    saved, sentences = _land([_entry(folder="knowledge")], _ctx("manager"))
    assert saved == [f"{AGENT}/knowledge/launch.mp4"] and sentences == []


def test_a_link_at_the_destination_or_a_part_is_refused(tree):
    outside = tree["root"].parent / "outside.mp4"
    outside.write_bytes(b"not the agent's")
    os.symlink(outside, tree["videos"] / "launch.mp4")
    saved, sentences = _land([_entry()], _ctx())
    assert saved == [] and "may not save files in that place now" in sentences[0]
    assert outside.read_bytes() == b"not the agent's" and not (tree["videos"] / TEMP).exists()


def test_a_hidden_file_that_is_a_link_is_not_saved(tree):
    (tree["videos"] / TEMP).unlink()
    os.symlink(tree["root"].parent, tree["videos"] / TEMP)
    saved, sentences = _land([_entry()], _ctx())
    assert saved == [] and "did not leave it where it said" in sentences[0]
    assert not os.path.lexists(tree["videos"] / TEMP)


def test_a_hidden_file_swapped_for_a_link_is_removed_after_the_rename(tree, monkeypatch):
    real = safe_fs.rename_beneath

    def swapped(root, src, dst, **kw):
        real(root, src, dst, **kw)
        target = Path(root) / dst
        target.unlink()
        os.symlink(tree["root"].parent, target)
    monkeypatch.setattr(safe_fs, "rename_beneath", swapped)
    saved, sentences = _land([_entry()], _ctx())
    assert saved == [] and "did not leave it where it said" in sentences[0]
    assert not os.path.lexists(tree["videos"] / "launch.mp4")


def test_a_check_s_judge_run_keeps_no_file(tree):
    saved, sentences = _land([_entry()], _ctx(read_only=True))
    assert saved == [] and sentences and not (tree["videos"] / TEMP).exists()


def test_more_than_eight_files_save_the_first_eight(tree):
    entries = []
    for i in range(rf.DECLARED_MAX + 1):
        name = f"part{i}.mp4"
        temp = f".{name}.{i:012x}.partial"
        (tree["videos"] / temp).write_bytes(b"x")
        entries.append(_entry(name, temp))
    saved, sentences = _land(entries, _ctx())
    assert len(saved) == rf.DECLARED_MAX and len(sentences) == 1


def test_a_call_that_answers_in_its_call_saves_as_its_session(tree, monkeypatch):
    from core.session import session_state
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: _ctx(display_name="Ana"))
    saved, sentences = asyncio.run(rf.land_for_session([_entry()], session_id="s1"))
    assert saved and sentences == []
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: None)
    (tree["videos"] / TEMP).write_bytes(b"again")
    saved, sentences = asyncio.run(rf.land_for_session([_entry()], session_id="s1"))
    assert saved == [] and "this chat may not save files" in sentences[0]
    assert (tree["videos"] / TEMP).exists()             # with no identity nothing is removed


def test_a_file_named_before_a_failed_try_counts_as_saved(tree, monkeypatch):
    from auth import path_policy
    from core.session import session_state
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: _ctx(display_name="Ana"))
    monkeypatch.setattr(rf, "SAVE_RETRY_S", 0.0)
    second = f".cut.mp4.{TAG}.partial"
    (tree["videos"] / second).write_bytes(b"second render")
    real = path_policy.check_host_path_access
    checks: list = []

    def flaky(path, ctx, **kw):
        checks.append(path.name)
        if len(checks) == 2:                            # the first try, at its second file
            raise ConnectionError("the database did not answer")
        return real(path, ctx, **kw)
    monkeypatch.setattr(path_policy, "check_host_path_access", flaky)
    saved, sentences = asyncio.run(rf.land_declared([_entry(), _entry("cut.mp4", second)], session_id="s1"))
    assert sentences == [] and len(saved) == 2 and len(tree["written"]) == 2
    assert (tree["videos"] / "launch.mp4").read_bytes() == b"render bytes"
    assert (tree["videos"] / "cut.mp4").read_bytes() == b"second render"


def test_the_hook_module_hands_the_save_its_road():
    from api.hooks import lifecycle
    from services.mcp import result_files
    assert result_files._after_written is lifecycle.after_written


def test_stopped_work_s_files_are_removed(tree):
    asyncio.run(rf.drop_declared([_entry()], agent=AGENT))
    assert not (tree["videos"] / TEMP).exists()


# --- the job's identity at the save ---------------------------------------------


@pytest.fixture
def wake_world(temp_db, monkeypatch):
    """Ana, a person of the agent, and her own chat."""
    from auth import providers, roles as auth_roles
    from storage import database as task_store
    from storage.agents import agent_store
    from storage.identity import db_users
    agent_store.create_agent(AGENT, "Film studio", collaborative=True, default_scope="user")
    db_users.upsert_user("ana-sub", "ana@test.com", "Ana", "member")
    chat_id = str(uuid.uuid4())
    task_store.create_chat(chat_id, "ana-sub", AGENT)
    roles = {"ana-sub": "member"}
    monkeypatch.setattr(providers, "effective_role_of",
                        lambda sub, agent, **kw: roles.get(sub, auth_roles.NO_ACCESS))
    row = {"id": "j1", "agent": AGENT, "chat_id": chat_id, "person": "ana-sub", "person_name": "Ana",
           "set_up_by": "", "set_up_by_name": "", "cap": "", "session_id": ""}
    return {"row": row, "chat": task_store.get_chat(chat_id), "roles": roles}


def test_a_job_saves_as_its_wake_runs_at_the_moment_of_the_save(wake_world):
    from services.tool_jobs import jobs
    ctx, gone = asyncio.run(jobs.wake_context(wake_world["row"], wake_world["chat"]))
    assert gone == "" and ctx.agent == AGENT and ctx.role == "member"
    wake_world["roles"]["ana-sub"] = "editor"           # read at the save, not at the open
    ctx, _ = asyncio.run(jobs.wake_context(wake_world["row"], wake_world["chat"]))
    assert ctx.role == "editor"
    wake_world["roles"].pop("ana-sub")
    ctx, why = asyncio.run(jobs.wake_context(wake_world["row"], wake_world["chat"]))
    assert ctx is None and why == jobs.SAVE_NO_AGENT


def test_the_job_s_record_is_its_stored_wake_s():
    from services.scheduler import delivery
    assert delivery.job_wake_record("ana", "", "member") == {"person": "ana", "role": "", "by": "", "cap": "member"}
    assert delivery.job_wake_record("", "nikos", "editor") == {"person": "", "role": "editor", "by": "nikos",
                                                              "cap": "editor"}


# --- a job's save, through the wake's own rule (``land_for_job``) ---------------


@pytest.fixture
def jw(tree, temp_db, monkeypatch):
    """The agent in a mode of the test's choice, Ana, Nikos and Maria with
    roles a test may change, and a save through ``land_for_job``."""
    from auth import providers, roles as auth_roles
    from storage.identity import db_users
    for sub, name in (("ana-sub", "Ana"), ("nikos-sub", "Nikos"), ("maria-sub", "Maria")):
        db_users.upsert_user(sub, f"{name.lower()}@test.com", name, "member")
    roles: dict[str, str] = {}
    monkeypatch.setattr(providers, "effective_role_of",
                        lambda sub, agent, **kw: roles.get(sub, auth_roles.NO_ACCESS))
    (tree["root"] / AGENT / "workspace" / "renders").mkdir(parents=True)

    def world(mode: str, owner: str, **row) -> dict:
        from core.session.visibility import shared_chat_owner, task_chat_owner
        from storage import database as task_store
        from storage.agents import agent_store
        shared = mode == "shared-only"
        agent_store.create_agent(AGENT, "Film studio", collaborative=not shared,
                                 default_scope="agent" if shared else "user")
        owner_sub = {"shared": shared_chat_owner(AGENT), "task": task_chat_owner(AGENT)}.get(owner, owner)
        chat_id = str(uuid.uuid4())
        task_store.create_chat(chat_id, owner_sub, AGENT)
        job = {"id": "j1", "agent": AGENT, "chat_id": chat_id, "person": "", "person_name": "",
               "set_up_by": "", "set_up_by_name": "", "cap": "", "session_id": "", **row}
        return job

    def save(job: dict, folder: str = "workspace/renders"):
        name = "cut.mp4"
        temp = f".{name}.{TAG}.partial"
        place = tree["root"] / AGENT / folder
        place.mkdir(parents=True, exist_ok=True)
        (place / temp).write_bytes(b"render bytes")
        entry = {"path": f"{AGENT}/{folder}/{name}", "staged": f"{AGENT}/{folder}/{temp}"}
        saved, sentences = asyncio.run(rf.land_for_job([entry], row=job))
        return saved, sentences, place / name, place / temp
    return {"world": world, "save": save, "roles": roles, **tree}



def test_a_persons_own_chat_saves_as_its_owner(jw):
    jw["roles"].update({"ana-sub": "editor"})                  # Nikos holds no role on the agent
    job = jw["world"]("collaborative", "ana-sub", person="nikos-sub", person_name="Nikos")
    from storage.identity import db_users
    ana = db_users.get_username_by_sub("ana-sub")              # the tree's users/ana makes hers ana-2
    saved, sentences, name, temp = jw["save"](job, f"users/{ana}/workspace/videos")
    assert saved and sentences == [] and name.exists() and not temp.exists()


@pytest.mark.parametrize("role, kept", [("editor", True), ("contributor", False)])
def test_a_shared_only_chat_saves_for_an_editor_and_not_below(jw, role, kept):
    jw["roles"]["ana-sub"] = role
    job = jw["world"]("shared-only", "shared", person="ana-sub", person_name="Ana")
    saved, sentences, name, temp = jw["save"](job)
    assert bool(saved) is kept and name.exists() is kept and not temp.exists()
    if not kept:
        assert sentences == ["The file cut.mp4 was not saved, because Ana may not save files from this "
                             "shared chat."]


def test_a_run_of_no_person_saves_at_its_makers_role_now(jw):
    jw["roles"]["maria-sub"] = "editor"
    job = jw["world"]("collaborative", "task", set_up_by="maria-sub", set_up_by_name="Maria")
    saved, _s, name, _t = jw["save"](job)
    assert saved and name.exists()
    name.unlink()
    jw["roles"]["maria-sub"] = "viewer"                        # lowered since the run started
    saved, sentences, name, temp = jw["save"](job)
    assert not saved and not name.exists() and not temp.exists()
    assert sentences == ["The file cut.mp4 was not saved, because Maria may not save files in that place now."]
    jw["roles"].pop("maria-sub")                               # Maria left: her run acts as a viewer
    saved, sentences, name, temp = jw["save"](job)
    assert not saved and not temp.exists()
    assert sentences == ["The file cut.mp4 was not saved, because Maria may not save files in that place now."]


def test_a_wake_that_names_no_role_saves_nothing(jw, monkeypatch):
    from services.scheduler import delivery_identity
    monkeypatch.setattr(delivery_identity, "wake_role",
                        lambda record, chat: delivery_identity.WakeRole("", "", False, False))
    job = jw["world"]("collaborative", "task", set_up_by="maria-sub", set_up_by_name="Maria")
    saved, sentences, name, temp = jw["save"](job)
    assert not saved and not name.exists() and not temp.exists()
    assert sentences == ["The file cut.mp4 was not saved, because Maria no longer has this agent."]


def test_a_save_is_never_above_the_jobs_cap(jw):
    jw["roles"]["ana-sub"] = "manager"                         # a manager may change the agent's knowledge
    job = jw["world"]("collaborative", "ana-sub", person="ana-sub", person_name="Ana")
    saved, _s, name, _t = jw["save"](job, "knowledge")
    assert saved and name.exists()
    name.unlink()
    saved, sentences, name, temp = jw["save"]({**job, "cap": "editor"}, "knowledge")
    assert not saved and not name.exists() and not temp.exists()
    assert sentences == ["The file cut.mp4 was not saved, because Ana may not save files in that place now."]


def test_a_job_whose_chat_is_gone_saves_nothing(jw):
    jw["roles"]["ana-sub"] = "editor"
    job = jw["world"]("collaborative", "ana-sub", person="ana-sub", person_name="Ana")
    saved, sentences, name, temp = jw["save"]({**job, "chat_id": "a-chat-that-is-gone"},
                                              "users/ana/workspace/videos")
    assert not saved and not name.exists() and not temp.exists()
    assert sentences == ["The file cut.mp4 was not saved, because its job was removed."]


def test_a_hidden_file_with_two_links_is_not_saved(tree):
    other = tree["videos"] / "elsewhere.mp4"
    os.link(tree["videos"] / TEMP, other)
    (tree["videos"] / "launch.mp4").write_bytes(b"the person's own cut")
    saved, sentences = _land([_entry()], _ctx())
    assert saved == [] and "did not leave it where it said" in sentences[0]
    assert not (tree["videos"] / TEMP).exists() and other.read_bytes() == b"render bytes"
    assert (tree["videos"] / "launch.mp4").read_bytes() == b"the person's own cut"

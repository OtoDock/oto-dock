"""No server writer puts a ``.git`` part into an agent's folder.

``services/path_roles.git_part`` is the one test of the part (``.git`` at any
depth, in any case, with any trailing dots or spaces). Every writer of the
server that takes a path, a name or a tree from a person, a session, a tool,
a package or a computer has one of the ends listed below; the list was
built from ``tests/core/agent_tree_sites.py``'s sites and the ``safe_fs``
callers that take such a name. A writer that asks the predicate must still
ask it: dropping the call fails its row. A read is untouched.
"""

from __future__ import annotations

import importlib
import inspect
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from services import path_roles

#: The writer asks ``git_part`` (directly, or through ``_check_git_part`` or
#: ``git_parts_of``) and refuses or skips the part.
ASKS = "asks the predicate"
#: The writer refuses or skips every part that starts with a dot.
DOT = "refuses or skips every part that starts with a dot"
#: The writer builds its own name and folder: they cannot be ``.git``.
OWN = "builds its own name"
#: The writer puts back bytes that stood at a path, at that path, for a
#: person whose right there is checked again: no part and no right changes.
PUTS_BACK = "puts back what stood there"

WRITERS = [
    ("api.agents.file_access", "_check_file_role", ASKS,
     "the files routes, uploads and an app's file writes and file fields, for every role"),
    ("api.agents.file_access", "_validate_op_paths", ASKS, "a move or a copy, by the name it lands under"),
    ("api.agents.file_io", "_copy_one_sync", ASKS, "a folder copy leaves a .git folder out"),
    ("api.media.uploads", "_resolve_upload_destination", ASKS, "an upload's or a folder's new name"),
    ("core.remote.sync.policy", "can_write_back", ASKS, "every write-back from a computer, the editor's grant"),
    ("api.media.wopi_access", "file_permissions", ASKS, "the editor's grant to a caller acting as no person"),
    ("api.hooks.paths", "_judge", ASKS,
     "every hook's write for a session: a Docker tool's save or render, a page a session names"),
    ("services.delegation.file_transfer", "perform_send_files", ASKS, "a delegation's copy of a tree"),
    ("services.delegation.result_files", "_classify", ASKS, "a worker's result files, named"),
    ("services.delegation.result_files", "_walk_dir", ASKS, "a worker's result files, in a named folder"),
    ("services.community.community_agent_template_store", "load_template_from_dir", ASKS,
     "a template's context files, which its install and its update write"),
    ("services.infra.git_writer", "_unsafe_part", ASKS, "the server's own git, every name it hands git"),
    ("services.apps.releases", "_walk_sized", DOT, "an app's release copy (and a blueprint export)"),
    ("services.apps.app_blueprints", "_safe_rel", DOT, "an .otoapp archive's members"),
    ("services.apps.app_folders", "validate_create", DOT, "the folders an app.json asks for"),
    ("services.mcp.mcp_output_relocation", "_parse_output_names", OWN,
     "a tool's output: a bare file name with a picture's extension"),
    ("services.mcp.result_files", "_save", OWN, "a tool's result file: the tool's name and a stamp, a folder that "
     "starts with a letter or a digit"),
    ("ws.dashboard_photos", "_land_photo", OWN, "a dashboard photo: uploads/photos/img_<hex>"),
    ("core.sandbox.skills_materializer", "_stage_skill", OWN,
     "a skill folder from the tools folder, whose install refuses a .git entry at any depth"),
    ("api.agents.files", "restore_recover_bin", PUTS_BACK,
     "the Recover bin's restore: an entry's own bytes back at the path it was deleted from; the request "
     "names entries, never a path"),
]


def _source_of(module: str, qualname: str) -> str:
    obj = importlib.import_module(module)
    for part in qualname.split("."):
        obj = getattr(obj, part)
    return inspect.getsource(obj)


@pytest.mark.parametrize("module, qualname, end, why", WRITERS, ids=[f"{m}.{q}" for m, q, *_ in WRITERS])
def test_every_writer_keeps_its_end(module, qualname, end, why):
    source = _source_of(module, qualname)
    if end == ASKS:
        assert "git_part" in source, f"{module}.{qualname} ({why}) no longer asks git_part"
    elif end == DOT:
        assert 'startswith(".")' in source, f"{module}.{qualname} ({why}) no longer refuses a dot part"
    elif end == PUTS_BACK:
        assert 'entry["rel_path"]' in source, f"{module}.{qualname} ({why}) no longer writes the entry's own path"


def test_the_restore_takes_entries_never_a_path():
    from api.agents.files import RecoverRestoreRequest
    assert set(RecoverRestoreRequest.model_fields) == {"entry_ids"}


@pytest.mark.parametrize("path", [".git", "a/.git/b", "workspace/repo/.GIT/config", ".git.", ".git ",
                                  "a\\.git\\hooks", ".Git/x"])
def test_a_git_part_is_found_at_any_depth_and_in_any_case(path):
    assert path_roles.git_part(path)


@pytest.mark.parametrize("path", ["", ".gitignore", "x.git", ".github/workflows", "git", "a/.gitkeep",
                                  "repo.git/HEAD"])
def test_a_name_that_only_looks_like_it_is_no_git_part(path):
    assert not path_roles.git_part(path)


def test_the_files_judge_refuses_a_write_beneath_git_for_every_role_and_keeps_the_read():
    from api.agents.file_access import _check_file_role
    for role in ("admin", "manager", "editor"):
        with pytest.raises(HTTPException) as refused:
            _check_file_role("workspace/repo/.git/config", role, writing=True, username="alice")
        assert refused.value.status_code == 403 and refused.value.detail == path_roles.GIT_PART_REFUSED
        _check_file_role("workspace/repo/.git/HEAD", role, writing=False, username="alice")


def test_a_copy_or_a_move_never_lands_a_git_folder(tmp_path):
    from api.agents.file_access import _validate_op_paths
    agent_dir = tmp_path / "agent"
    (agent_dir / "workspace" / "repo" / ".git").mkdir(parents=True)
    (agent_dir / "workspace" / "other").mkdir()
    with pytest.raises(HTTPException) as refused:
        _validate_op_paths(["workspace/repo/.git"], "workspace/other", agent_dir=agent_dir, role="admin",
                           username="", writing_on_source=False)
    assert refused.value.detail == path_roles.GIT_PART_REFUSED
    resolved, _dest = _validate_op_paths(["workspace/repo"], "workspace/other", agent_dir=agent_dir,
                                         role="admin", username="", writing_on_source=True)
    assert [norm for norm, _ in resolved] == ["workspace/repo"]


def test_a_folder_copy_leaves_its_git_folder_out(tmp_path, monkeypatch):
    import config
    from api.agents import file_io
    from services.infra import safe_fs
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    repo = tmp_path / "a1" / "workspace" / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "hooks" / "post-commit").write_text("#!/bin/sh")
    (repo / "readme.md").write_text("hi")
    monkeypatch.setattr(file_io, "_assert_no_symlink_escape", lambda *a: None)
    (tmp_path / "a1" / "workspace" / "copies").mkdir()
    target = file_io._copy_one_sync("a1", "a1/workspace/repo", "a1/workspace/copies", "workspace",
                                    safe_fs.CopyBudget(max_entries=None, max_bytes=None))
    copied = tmp_path / target
    assert (copied / "readme.md").read_text() == "hi" and not (copied / ".git").exists()


@pytest.mark.parametrize("rel, back", [("workspace/.git/config", False), ("workspace/repo/.GIT/hooks/x", False),
                                       ("users/alice/workspace/.git ", False), ("workspace/repo/x.md", True)])
def test_a_write_back_from_a_computer_never_lands_beneath_git(rel, back):
    from core.remote.sync.policy import can_write_back
    assert can_write_back(rel, "admin", "alice") is back


def test_the_editor_grant_of_a_caller_acting_as_no_person_is_view_beneath_git():
    from api.media.wopi_access import file_permissions
    nobody = SimpleNamespace(can_access_agent=lambda agent: True, acting_sub=None)
    assert file_permissions(nobody, "a1", "workspace/repo/.git/config") == "view"
    assert file_permissions(nobody, "a1", "workspace/repo/notes.docx") == "edit"


def test_the_writers_that_keep_a_dot_rule_or_their_own_names_cannot_make_a_git_part():
    from services.apps import app_folders
    from services.apps.app_deploy import DeployError
    from services.mcp import mcp_manifest_blocks, mcp_output_relocation
    with pytest.raises(DeployError):
        app_folders.validate_create(["workspace/.git"], {"read": ["workspace/"], "write": []}, shared=True)
    assert not mcp_manifest_blocks.result_files_subdir_ok(".git")
    assert mcp_output_relocation._parse_output_names("(screenshots/.git) (screenshots/.git.png)",
                                                     "screenshots") == [".git.png"]
    assert not path_roles.git_part(".git.png")
    assert path_roles.git_parts_of("", [".git", "a.md", ".GIT", ".gitignore"]) == [".git", ".GIT"]


def test_the_servers_git_refuses_the_part_in_any_form():
    from services.infra import git_writer
    for name in ("x/.git/config", ".GIT/HEAD", "a/.git./b"):
        assert git_writer._unsafe_part(name)
    assert not git_writer._unsafe_part("context/notes.md")


def _hook_session(tmp_path, monkeypatch):
    """A session of agent ``a1`` whose role may write its workspace."""
    import config
    from api.hooks import paths
    from auth.path_policy import PathDecision
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    (tmp_path / "a1" / "workspace" / "repo" / ".git").mkdir(parents=True)
    monkeypatch.setattr(paths, "_writes_no_files", lambda sid, c: False)
    monkeypatch.setattr(paths, "check_host_path_access", lambda real, ctx, writing: PathDecision(allowed=True))
    return SimpleNamespace(agent="a1", placement=SimpleNamespace(needs_path_translation=False))


def test_the_hooks_judge_refuses_a_write_beneath_git_and_keeps_the_read(tmp_path, monkeypatch):
    """A Docker tool's save for a session passes this judge
    (``resolve-path``, ``resolve-tool-arg-paths`` with ``writing``)."""
    from api.hooks import paths
    ctx = _hook_session(tmp_path, monkeypatch)
    (tmp_path / "a1" / "workspace" / "to-git").symlink_to(tmp_path / "a1" / "workspace" / "repo" / ".git")
    for asked in ("workspace/repo/.git/config", "workspace/.GIT/hooks/post-checkout", "workspace/to-git/x"):
        assert paths._judge("s1", ctx, tmp_path / "a1" / asked, writing=True) == (
            None, path_roles.GIT_PART_REFUSED), asked
        assert paths._judge("s1", ctx, tmp_path / "a1" / asked, writing=False)[0] is not None, asked
    assert paths._judge("s1", ctx, tmp_path / "a1" / "workspace" / "repo" / "notes.md", writing=True)[0]


def test_the_artifact_page_never_lands_beneath_git(tmp_path, monkeypatch):
    from api.hooks import artifacts
    ctx = _hook_session(tmp_path, monkeypatch)
    scope = tmp_path / "a1" / "workspace"
    rel = artifacts._save_page("s1", ctx, tmp_path / "a1", scope, "repo/.git/page.html", "Page", "<p>x</p>")
    assert rel == "a1/workspace/generated-ui/page.html"
    assert not (tmp_path / "a1" / "workspace" / "repo" / ".git" / "page.html").exists()

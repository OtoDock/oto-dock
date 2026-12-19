"""An agent folder behind a link is not made to work: apps, uploads, the
copy to computers and chat pictures each say so in one sentence
(``core.agent_folder.LINKED_FOLDER``), and an agent whose folder is no link
answers as before. Uploads: ``tests/media/test_uploads.py``; a folder app's
deploy: ``tests/apps/test_app_deploy.py``."""

from __future__ import annotations

import asyncio
import logging

import pytest
from fastapi import HTTPException

from core import agent_folder


@pytest.fixture
def agents(tmp_path, monkeypatch):
    """``pa``'s folder is a link the operator made; ``pb``'s is a folder."""
    import config
    root = tmp_path / "agents"
    real = tmp_path / "big-disk" / "pa"
    (real / "workspace" / "apps").mkdir(parents=True)
    root.mkdir()
    (root / "pa").symlink_to(real)
    (root / "pb" / "workspace" / "apps").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", root)
    return root, real


def test_only_a_folder_that_is_a_link_is_one(agents):
    assert agent_folder.is_link("pa") and not agent_folder.is_link("pb") and not agent_folder.is_link("")


def test_a_file_app_pinned_on_a_linked_agent_says_so(agents):
    from services.apps import releases
    root, real = agents
    (real / "workspace" / "apps" / "board.html").write_text("<p>x</p>")
    row = {"id": "r1", "agent": "pa", "username": "", "slug": "board", "rel_path": "workspace/apps/board.html"}
    with pytest.raises(releases.ReleaseInvalid) as refused:
        releases.cut_release(row, root / "pa" / "workspace" / "apps" / "board.html")
    assert str(refused.value) == agent_folder.LINKED_FOLDER
    with pytest.raises(releases.ReleaseInvalid) as other:
        releases.cut_release(dict(row, agent="pb"), root / "pb" / "workspace" / "apps" / "missing.html")
    assert str(other.value) != agent_folder.LINKED_FOLDER


def test_a_templates_app_on_a_linked_agent_is_refused_before_anything_is_written(agents, monkeypatch):
    from services.community import catalog_apps
    from storage.agents import agent_store
    monkeypatch.setattr(agent_store, "get_agent", lambda slug: {"slug": slug})
    monkeypatch.setattr(catalog_apps, "mode_refusal", lambda row, kind: "")
    monkeypatch.setattr(catalog_apps, "name_taken", lambda *a: False)
    monkeypatch.setattr(catalog_apps, "has_room", lambda *a: True)
    refused = catalog_apps.install_refusal("pa", "board", "agent", "")
    assert refused is not None and refused.status == 409 and refused.detail == agent_folder.LINKED_FOLDER
    assert catalog_apps.install_refusal("pb", "board", "agent", "") is None


def test_the_copy_to_computers_logs_the_sentence_once_per_agent(agents, monkeypatch, caplog):
    from services.remote import workspace_fanout
    monkeypatch.setattr(workspace_fanout, "_linked_told", set())
    with caplog.at_level(logging.WARNING, logger="otodock.workspace-fanout"):
        for _ in range(3):
            workspace_fanout._source_refused("pa", "workspace/x.md", OSError())
        workspace_fanout._source_refused("pb", "workspace/x.md", OSError())
    lines = [r.getMessage() for r in caplog.records]
    assert sum(agent_folder.LINKED_FOLDER in m for m in lines) == 1
    assert any("pb/workspace/x.md: source refused" in m for m in lines)


def test_a_chat_picture_of_a_linked_agent_says_so(agents):
    from api.media import media
    root, real = agents
    (real / "workspace" / "pic.png").write_bytes(b"png")
    info = {"abs_path": str(root / "pa" / "workspace" / "pic.png"), "agent": "pa", "media_kind": "image"}
    with pytest.raises(HTTPException) as refused:
        asyncio.run(media._open_or_repull("t" * 16, info))
    assert refused.value.status_code == 409 and refused.value.detail == agent_folder.LINKED_FOLDER
    (root / "pb" / "workspace" / "elsewhere").symlink_to(real / "workspace")
    other = {"abs_path": str(root / "pb" / "workspace" / "elsewhere" / "pic.png"), "agent": "pb",
             "media_kind": "image"}
    with pytest.raises(HTTPException) as hidden:
        asyncio.run(media._open_or_repull("u" * 16, other))
    assert hidden.value.status_code == 404

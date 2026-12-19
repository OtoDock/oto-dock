"""The bound on an always-loaded skill: a skill of a tool that does not ship with the platform, marked to load in
every chat and longer than ALWAYS_MAX_BYTES, loads when needed."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

import config
from services.mcp import mcp_manifest_parse
from services.mcp.mcp_manifest_parse import ALWAYS_MAX_BYTES, _parse_manifest


@pytest.fixture
def mcps_dir(tmp_path, monkeypatch):
    root = tmp_path / "mcps"
    monkeypatch.setattr(config, "MCPS_DIR", root)
    monkeypatch.setattr(mcp_manifest_parse, "BOUNDED", set())
    return root


def _tool(root, where: str, *, size: int, description: str = "How to use it.", category: str = "custom"):
    folder = root / where / "longguide"
    (folder / "skills").mkdir(parents=True)
    (folder / "skills" / "guide.md").write_text("x" * size, encoding="utf-8")
    manifest = {"name": "longguide", "label": "Long Guide", "description": "A tool.", "version": "1.0.0",
                "category": category, "server": {"runtime": "python", "transport": "stdio", "command": "x"},
                "skills": [{"id": "guide", "file": "skills/guide.md", "description": description,
                            "loading": "always"}]}
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder / "manifest.json"


def _loading(path) -> str:
    manifest = _parse_manifest(path)
    assert manifest is not None
    return manifest.skills[0].loading


def test_a_long_always_skill_of_a_tool_that_does_not_ship_loads_when_needed(mcps_dir):
    # Decided by the folder: a catalog tool that calls itself "custom" is bound too.
    assert _loading(_tool(mcps_dir, "community", size=ALWAYS_MAX_BYTES + 1, category="custom")) == "on_demand"
    assert mcp_manifest_parse.BOUNDED == {("longguide", "guide")}


def test_a_skill_at_the_bound_still_loads_in_every_chat(mcps_dir):
    assert _loading(_tool(mcps_dir, "community", size=ALWAYS_MAX_BYTES)) == "always"


def test_a_first_party_card_keeps_its_stamp(mcps_dir):
    assert _loading(_tool(mcps_dir, "custom", size=ALWAYS_MAX_BYTES * 2)) == "always"
    assert mcp_manifest_parse.BOUNDED == set()


def test_a_long_skill_with_no_description_keeps_loading_in_every_chat(mcps_dir):
    assert _loading(_tool(mcps_dir, "community", size=ALWAYS_MAX_BYTES + 1, description="")) == "always"


def test_the_admins_are_told_once_which_skills_the_bound_changed(mcps_dir, temp_db):
    from services.community import skill_bound
    _loading(_tool(mcps_dir, "community", size=ALWAYS_MAX_BYTES + 1))
    fired = AsyncMock()
    with patch("services.notifications.notification_manager.fire_notification", new=fired), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}):
        assert asyncio.run(skill_bound.tell_admins())
        assert asyncio.run(skill_bound.tell_admins()) is None
    assert fired.call_count == 1
    assert fired.call_args.kwargs["body"] == (
        "longguide's skill guide now loads when needed: it is longer than a skill that loads in every chat may be.")

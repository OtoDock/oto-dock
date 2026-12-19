"""Tests for the community-agents installer.

Covers:
- Template parsing + validation (load_template_from_dir)
- Pre-flight (MCP-not-in-any-catalog hard error)
- Slug collision suggestion
- Admin cascade: all MCPs resolved inline, no requests
- Manager cascade: batch_id generated, mcp_assignment_requests rows created
- Task/trigger/notification seeding (idempotent)
- Cascade cleanup invariants
- Notification batching (one per admin per batch)
- Batch completion follow-up notification

Run: cd proxy && venv/bin/pytest tests/mcp/test_community_agent_installer.py -v
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

ADMIN_SUB = "user-admin"
MANAGER_SUB = "user-manager"


def _write_template(
    tmp_path: Path,
    *,
    slug: str = "demo-template",
    mcps: list[dict] | None = None,
    tasks: list[dict] | None = None,
    triggers: list[dict] | None = None,
    notifications: list[dict] | None = None,
    setup_md: str | None = None,
    user_setup_md: str | None = None,
    skills: list[dict] | None = None,
    context_files: dict[str, str] | None = None,
    dashboards: list[dict] | None = None,
    dashboard_files: dict[str, str] | None = None,
    apps: dict[str, dict] | None = None,
    user_apps: dict[str, dict] | None = None,
    checks: dict[str, dict] | None = None,
    agent_json_extra: dict | None = None,
) -> Path:
    """Write a minimal valid template directory under tmp_path/<slug>/.

    ``apps`` / ``user_apps`` map an app slug to its ``app.json`` (an
    optional ``_blueprint`` key becomes ``blueprint.json``, ``_files`` extra
    files); ``checks`` map a check name to its document (an optional
    ``_script`` key becomes the script the document names)."""
    template_dir = tmp_path / slug
    template_dir.mkdir(parents=True, exist_ok=True)

    agent_json = {
        "schema_version": "1",
        "slug": slug,
        "display_name": slug.replace("-", " ").title(),
        "description": "Test template",
        "color": "#10B981",
        "version": "1.0.0",
        **(agent_json_extra or {}),
    }
    (template_dir / "agent.json").write_text(json.dumps(agent_json))
    for folder, items in (("apps", apps), ("user-apps", user_apps)):
        for app_slug, manifest in (items or {}).items():
            manifest = dict(manifest)
            blueprint = manifest.pop("_blueprint", None)
            extra = manifest.pop("_files", {})
            root = template_dir / folder / app_slug
            (root / "client").mkdir(parents=True, exist_ok=True)
            (root / "app.json").write_text(json.dumps(manifest))
            (root / "client" / "index.html").write_text("<p>app</p>")
            if blueprint is not None:
                (root / "blueprint.json").write_text(json.dumps(blueprint))
            for rel, content in extra.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(content)
    for name, doc in (checks or {}).items():
        doc = dict(doc)
        script = doc.pop("_script", None)
        root = template_dir / "checks" / name
        root.mkdir(parents=True, exist_ok=True)
        (root / "check.json").write_text(json.dumps(doc))
        if script is not None:
            (root / doc["script"]["run"]).write_text(script)
    (template_dir / "agent.md").write_text("# Test Prompt\n")
    (template_dir / "mcps.json").write_text(
        json.dumps({"required": mcps or []})
    )
    (template_dir / "README.md").write_text("# README\n")
    if tasks:
        (template_dir / "tasks.json").write_text(json.dumps({"tasks": tasks}))
    if triggers:
        (template_dir / "triggers.json").write_text(json.dumps({"triggers": triggers}))
    if notifications:
        (template_dir / "notifications.json").write_text(
            json.dumps({"notifications": notifications})
        )
    if setup_md is not None:
        (template_dir / "setup.md").write_text(setup_md)
    if user_setup_md is not None:
        (template_dir / "user-setup.md").write_text(user_setup_md)
    if skills is not None:
        (template_dir / "skills.json").write_text(json.dumps({"required": skills}))
    if context_files:
        context_dir = template_dir / "context"
        context_dir.mkdir()
        for rel, content in context_files.items():
            (context_dir / rel).write_text(content)
    if dashboards is not None:
        (template_dir / "dashboards.json").write_text(
            json.dumps({"dashboards": dashboards})
        )
        dash_dir = template_dir / "dashboards"
        dash_dir.mkdir(exist_ok=True)
        for name, content in (dashboard_files or {}).items():
            (dash_dir / name).write_text(content)
    return template_dir


def _install_admin(template_dir: Path, target_slug: str = "demo-agent",
                   installer_sub: str | None = ADMIN_SUB,
                   installer_role: str = "admin"):
    # Tests stage templates as plain on-disk dirs and install directly via
    # the shared orchestrator. Production code only uses
    # ``install_from_catalog`` (which fetches the tarball first); this helper
    # skips the fetch since the test owns the dir.
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    template = load_template_from_dir(template_dir)
    return asyncio.run(install_from_extracted_template(
        template=template, target_slug=target_slug,
        installer_user_sub=installer_sub, installer_role=installer_role,
        source_label="test",
    ))


# ---------------------------------------------------------------------------
# Template parsing
# ---------------------------------------------------------------------------

class TestTemplateLoading:
    def test_minimal_valid_template(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path)
        template = load_template_from_dir(tdir)
        assert template.slug == "demo-template"
        assert template.display_name == "Demo Template"
        assert template.mcps == []
        assert template.tasks == []
        assert template.context_files == {}

    def test_missing_agent_json_raises(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = tmp_path / "bad"
        tdir.mkdir()
        (tdir / "prompt.md").write_text("x")
        (tdir / "mcps.json").write_text("{}")
        (tdir / "README.md").write_text("x")
        with pytest.raises(TemplateValidationError, match="agent.json"):
            load_template_from_dir(tdir)

    def test_invalid_slug_in_agent_json(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = tmp_path / "demo"
        tdir.mkdir()
        (tdir / "agent.json").write_text(json.dumps({
            "slug": "BadSlug", "display_name": "x", "version": "1.0.0",
        }))
        (tdir / "prompt.md").write_text("x")
        (tdir / "mcps.json").write_text("{}")
        (tdir / "README.md").write_text("x")
        with pytest.raises(TemplateValidationError, match="invalid slug"):
            load_template_from_dir(tdir)

    def test_invalid_cron_in_tasks(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, tasks=[{
            "slug": "bad-task", "description": "x", "scope": "agent",
            "prompt": "echo",
            "schedule": {"type": "cron", "cron": "not a cron"},
        }])
        with pytest.raises(TemplateValidationError, match="invalid cron"):
            load_template_from_dir(tdir)

    def test_valid_task_with_cron_schedule(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, tasks=[{
            "slug": "good-task", "description": "Test",
            "scope": "user", "prompt": "echo",
            "schedule": {"type": "cron", "cron": "0 9 * * *"},
            "default_state": "paused",
        }])
        template = load_template_from_dir(tdir)
        assert len(template.tasks) == 1
        assert template.tasks[0].cron == "0 9 * * *"

    def test_setup_md_parsed_when_present(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, setup_md="## Setup steps\n1. Do X\n")
        template = load_template_from_dir(tdir)
        assert template.setup_md is not None
        assert "Setup steps" in template.setup_md

    def test_context_collected(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, context_files={
            "methodology.md": "## Methodology", "glossary.txt": "terms",
        })
        template = load_template_from_dir(tdir)
        assert set(template.context_files.keys()) == {
            "context/methodology.md", "context/glossary.txt",
        }


class TestTemplateAppsAndChecks:
    """Folder apps in ``apps/`` (shared) and ``user-apps/`` (per member),
    checks in ``checks/``: what the loader admits, what it hashes, what it
    persists."""

    HOME = {"title": "Home", "egress": ["api.open-meteo.com"],
            "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}

    def test_a_tool_the_page_only_looks_at_is_no_need_of_the_template(self, tmp_path, temp_db):
        """A user app's ``setup.status`` names a tool to grade: the template
        needs it no more than before, so its install switches nothing on
        for it, and the member's own approval is not asked for it."""
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        graded = {**self.HOME, "actions": [{"id": "s", "label": "State", "type": "platform",
                                            "method": "setup.status", "mcps": ["schedules-mcp"]}]}
        tdir = _write_template(tmp_path, user_apps={"home": graded})
        home = load_template_from_dir(tdir).apps[0]
        assert home.requires_mcps == [] and home.owner_approval is False

    def test_both_folders_discovered_with_their_hashes(self, tmp_path, temp_db):
        from services.community import template_sig
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        tdir = _write_template(
            tmp_path, agent_json_extra={"collaborative": True},
            apps={"board": {"title": "Board", "requires": {"mcps": ["github-mcp"]},
                            "_blueprint": {"format": 1, "tasks": [{"slug": "r", "description": "R", "prompt": "go"}]}}},
            user_apps={"home": {**self.HOME, "_blueprint": {"roles": ["editor"], "auto_create_for_new_users": False}}},
        )
        template = load_template_from_dir(tdir)
        by_slug = {a.slug: a for a in template.apps}
        assert set(by_slug) == {"board", "home"}
        board, home = by_slug["board"], by_slug["home"]
        assert board.visibility == "agent" and home.visibility == "user"
        assert board.title == "Board" and board.requires_mcps == ["github-mcp"]
        assert [m.name for m in template.mcps] == ["github-mcp"]
        assert board.blueprint["tasks"][0]["slug"] == "r"
        assert home.roles == ["editor"] and home.auto_create_for_new_users is False
        assert board.auto_create_for_new_users is True and board.roles is None
        # The hashes: the tree without app.json (blueprint.json stays, it
        # travels verbatim), the manifest, the consent sig.
        assert home.tree_sha == template_sig.tree_sha(
            tdir / "user-apps/home", ["blueprint.json", "client/index.html"])
        assert home.app_json_sha == template_sig.sha256_text(template_sig.canonical(self.HOME))
        assert home.sig == template_sig.template_app_sig(self.HOME, home.blueprint, home.tree_sha)
        assert home.owner_approval is False
        assert board.sig != home.sig

    def test_signature_pins_and_ignores_formatting(self, tmp_path, temp_db):
        from services.community import template_sig
        doc = {"title": "X", "egress": ["api.open-meteo.com"]}
        assert template_sig.template_app_sig(doc, None, "abc") == \
            "b08d34904992bac762cdc2366e81dcbea1911fb932be03e8146ad17c6169c1a9"
        assert template_sig.template_app_sig({"egress": ["api.open-meteo.com"], "title": "X"}, None, "abc") == \
            template_sig.template_app_sig(doc, None, "abc")
        assert template_sig.check_sig({"name": "lint", "judge": {"rubric": "r"}}, "s") == \
            template_sig.sha256_text('{"doc":{"judge":{"rubric":"r"},"name":"lint"},"script_sha256":"s"}')
        # app.json never enters the tree hash (the importer rewrites it).
        root = tmp_path / "t"
        (root / "client").mkdir(parents=True)
        (root / "client" / "index.html").write_text("<p>x</p>")
        (root / "app.json").write_text('{"title": "a"}')
        rels = ["app.json", "client/index.html"]
        first = template_sig.tree_sha(root, rels)
        (root / "app.json").write_text('{"title": "b"}')
        assert template_sig.tree_sha(root, rels) == first
        (root / "client" / "index.html").write_text("<p>y</p>")
        assert template_sig.tree_sha(root, rels) != first

    def test_the_tree_hash_keeps_its_format_and_never_reads_through_a_swap(self, tmp_path, temp_db,
                                                                           monkeypatch):
        # The registry's generator hashes the same bytes the same way, so the
        # hex of a fixed tree is pinned. A file swapped for a link (even one
        # naming the same bytes) or a FIFO after the walk is refused, never
        # read through.
        import os

        from services.apps import releases
        from services.community import template_sig
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        root = tmp_path / "pinned"
        (root / "client").mkdir(parents=True)
        (root / "server").mkdir()
        (root / "app.json").write_text('{"title": "Pinned"}')
        (root / "blueprint.json").write_text('{"format": 1}')
        (root / "client" / "index.html").write_text("<p>pinned</p>")
        (root / "server" / "index.ts").write_text("export {}\n")
        rels = [rel for rel, _path in releases.walk_tree(root)]
        assert template_sig.tree_sha(root, rels) == \
            "ff0a1d86591ab4399df0479962fba577e57f38ee6f3f2807206d4148948fbcc7"
        twin = tmp_path / "twin.html"
        twin.write_text("<p>pinned</p>")
        page = root / "client" / "index.html"
        page.unlink()
        page.symlink_to(twin)
        with pytest.raises(OSError):
            template_sig.tree_sha(root, rels)
        page.unlink()
        os.mkfifo(page)
        with pytest.raises(OSError):
            template_sig.tree_sha(root, rels)
        # The loader: the walk judged the tree, then the page became a link.
        tdir = _write_template(tmp_path, user_apps={"home": self.HOME},
                               agent_json_extra={"collaborative": True})
        twin.write_text("<p>app</p>")
        real_walk = releases.walk_tree

        def swapping(source):
            files = real_walk(source)
            target = Path(source) / "client" / "index.html"
            if not target.is_symlink():
                target.unlink()
                target.symlink_to(twin)
            return files

        monkeypatch.setattr(releases, "walk_tree", swapping)
        with pytest.raises(TemplateValidationError):
            load_template_from_dir(tdir)

    def test_owner_approval_predicate(self, temp_db):
        from services.community.template_sig import needs_owner
        base = {"title": "H", "egress": ["a.example"], "exports": {"methods": {}},
                "external": {"links": ["z"]},
                "files": {"read": ["workspace/x/"]},
                "actions": [{"id": "s", "type": "platform", "method": "setup.status", "label": "S"},
                            {"id": "f", "type": "data_feed", "feed": "tasks", "label": "F"},
                            {"id": "p", "type": "send_prompt", "prompt": "hi", "label": "P"}]}
        assert needs_owner(base) is False
        for change in (
            {"actions": [{"id": "t", "type": "mcp_tool", "mcp": "m", "tool": "t", "label": "T"}]},
            {"actions": [{"id": "t", "type": "fire_task", "task": "r", "label": "T"}]},
            {"actions": [{"id": "w", "type": "platform", "method": "files.write", "label": "W"}]},
            {"handlers": {"on_schedule": {"x": {"cron": "0 7 * * *"}}}},
            {"steps": {"x": {"run": "x.sh"}}},
            {"inbound": {"x": {"verify": "stripe", "secret": "S", "handler": "h"}}},
            {"secrets": [{"name": "S"}]},
            {"files": {"write": ["workspace/x/"]}},
            {"bindings": [{"name": "b", "agent": "x", "app": "y"}]},
        ):
            assert needs_owner({**base, **change}) is True, change

    def test_user_app_rules_and_mode(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        for slug, manifest, message in (
            ("inb", {**self.HOME, "inbound": {"s": {"verify": "stripe", "secret": "S", "handler": "h"}}},
             "inbound hooks"),
            ("kn", {**self.HOME, "files": {"read": ["knowledge/docs/"]}}, "never knowledge/"),
        ):
            tdir = _write_template(tmp_path, slug=f"tpl-{slug}", user_apps={"home": manifest})
            with pytest.raises(TemplateValidationError, match=message):
                load_template_from_dir(tdir)
        # A per-user app may wake on a trigger since 1.7: its blueprint names
        # the triggers each copy gets, aimed at the manifest's handlers.
        waking = {**self.HOME, "handlers": {"on_trigger": ["ping"]}}
        tdir = _write_template(tmp_path, slug="tpl-wake", user_apps={"home": dict(
            waking, _blueprint={"triggers": [{"slug": "ping", "handler": "ping", "description": "Ping"}]})})
        home = load_template_from_dir(tdir).apps[0]
        assert home.blueprint["triggers"][0]["handler"] == "ping" and home.owner_approval is True
        for slug, blueprint, message in (
            ("nolist", {"triggers": {"slug": "ping"}}, "must be a list"),
            ("badslug", {"triggers": [{"slug": "Ping!", "handler": "ping"}]}, "lowercase letters"),
            ("long", {"triggers": [{"slug": "p" * 62, "handler": "ping"}]}, "at most 64 characters"),
            ("twice", {"triggers": [{"slug": "ping", "handler": "ping"}, {"slug": "ping", "handler": "ping"}]},
             "listed twice"),
            ("nohandler", {"triggers": [{"slug": "ping", "handler": "pong"}]}, "not one of the handlers in app.json's"),
            ("many", {"triggers": [{"slug": f"t{i}", "handler": "ping"} for i in range(9)]}, "at most 8"),
        ):
            tdir = _write_template(tmp_path, slug=f"tpl-{slug}",
                                   user_apps={"home": dict(waking, _blueprint=blueprint)})
            with pytest.raises(TemplateValidationError, match=message):
                load_template_from_dir(tdir)
        # A per-user app on a Shared-only template, a shared app on a
        # Personal-only one: the mode rule of the dashboards.
        tdir = _write_template(tmp_path, slug="shared-only", user_apps={"home": self.HOME},
                               agent_json_extra={"collaborative": False, "default_scope": "agent"})
        with pytest.raises(TemplateValidationError, match="not offered"):
            load_template_from_dir(tdir)
        tdir = _write_template(tmp_path, slug="personal-only", apps={"board": {"title": "B"}},
                               agent_json_extra={"collaborative": False, "default_scope": "user"})
        with pytest.raises(TemplateValidationError, match="not offered"):
            load_template_from_dir(tdir)
        # The Personal Assistant's shape: Personal-only with a per-user app.
        tdir = _write_template(tmp_path, slug="pa-shape", user_apps={"home": self.HOME},
                               agent_json_extra={"collaborative": False, "default_scope": "user"})
        assert [a.visibility for a in load_template_from_dir(tdir).apps] == ["user"]

    def test_slug_clash_caps_and_missing_page(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, slug="clash", apps={"home": {"title": "A"}},
                               user_apps={"home": self.HOME}, agent_json_extra={"collaborative": True})
        with pytest.raises(TemplateValidationError, match="used by another app"):
            load_template_from_dir(tdir)
        tdir = _write_template(tmp_path, slug="many", agent_json_extra={"collaborative": True},
                               apps={f"a{i}": {"title": "A"} for i in range(3)},
                               user_apps={f"u{i}": self.HOME for i in range(2)})
        with pytest.raises(TemplateValidationError, match="at most 4 apps"):
            load_template_from_dir(tdir)
        tdir = _write_template(tmp_path, slug="nopage", user_apps={"home": self.HOME})
        (tdir / "user-apps/home/client/index.html").unlink()
        with pytest.raises(TemplateValidationError, match="client/index.html"):
            load_template_from_dir(tdir)
        tdir = _write_template(tmp_path, slug="badbp", user_apps={"home": {**self.HOME, "_blueprint": [1]}})
        with pytest.raises(TemplateValidationError, match="blueprint.json must be an object"):
            load_template_from_dir(tdir)

    CHECK = {"name": "lint", "description": "Lint the change", "mandatory": True,
             "applies": ["chats"], "script": {"run": "lint.sh", "timeout": 60},
             "judge": {"rubric": "Is it tidy?"}, "_script": "#!/bin/sh\nexit 0\n"}

    def test_checks_discovered_validated_and_hashed(self, tmp_path, temp_db):
        from services.checks import documents
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, checks={"lint": self.CHECK,
                                                 "review": {"name": "review", "judge": {"rubric": "r"}}})
        template = load_template_from_dir(tdir)
        by_name = {c.name: c for c in template.checks}
        assert set(by_name) == {"lint", "review"}
        lint = by_name["lint"]
        assert lint.mandatory is True and lint.script_name == "lint.sh"
        assert lint.script == "#!/bin/sh\nexit 0\n"
        assert lint.doc["applies"] == ["chats"] and lint.doc["rounds"] == documents.DEFAULT_ROUNDS
        assert lint.doc_sha256 == documents.sha256_text(documents.canonical_json(lint.doc))
        assert lint.script_sha256 == documents.sha256_text(b"#!/bin/sh\nexit 0\n")
        assert by_name["review"].mandatory is False and by_name["review"].script_sha256 == ""
        # A bad document fails the template with the validator's words; a
        # name that is not the folder's, a missing script and the cap too.
        for name, doc, message in (
            ("bad", {"name": "bad", "rounds": 9, "judge": {"rubric": "r"}}, "rounds"),
            ("other", {"name": "not-other", "judge": {"rubric": "r"}}, "folder's"),
            ("noscript", {"name": "noscript", "script": {"run": "x.sh"}}, "not in the check's folder"),
        ):
            tdir = _write_template(tmp_path, slug=f"chk-{name}", checks={name: doc})
            with pytest.raises(TemplateValidationError, match=message):
                load_template_from_dir(tdir)
        tdir = _write_template(tmp_path, slug="chk-many",
                               checks={f"c{i}": {"name": f"c{i}", "judge": {"rubric": "r"}} for i in range(9)})
        with pytest.raises(TemplateValidationError, match="at most 8 checks"):
            load_template_from_dir(tdir)

    def test_persisted_record_carries_apps_checks_and_the_baseline(self, tmp_path, temp_db):
        import hashlib

        from services.community import template_sig
        from services.community.community_agent_template_store import (
            BASELINE_FORMAT,
            app_item_from_dict,
            app_item_to_dict,
            item_projection,
            load_template_from_dict,
            load_template_from_dir,
            template_to_persistable_dict,
        )
        tdir = _write_template(
            tmp_path, agent_json_extra={"collaborative": True},
            apps={"board": {"title": "Board"}}, user_apps={"home": self.HOME},
            checks={"lint": self.CHECK},
            context_files={"notes.md": "See /agents/{agent_slug}/config"},
            user_setup_md="Welcome to {agent_slug}",
            dashboards=[{"slug": "brief", "file": "b.html", "visibility": "user"}],
            dashboard_files={"b.html": "<h1>{agent_slug}</h1>"},
            tasks=[{"slug": "daily", "description": "D", "scope": "user", "prompt": "do",
                    "schedule": {"type": "cron", "cron": "0 9 * * *"}, "default_state": "active"}],
        )
        template = load_template_from_dir(tdir)
        data = template_to_persistable_dict(template, agent_slug="my-agent")
        assert data["baseline_format"] == BASELINE_FORMAT
        # The template's record keeps no app: each is a record of the agent's
        # catalog apps.
        assert "apps" not in data and "user_apps" not in data
        by_slug = {a.slug: a for a in template.apps}
        assert app_item_to_dict(by_slug["home"])["owner_approval"] is False
        assert "owner_approval" not in app_item_to_dict(by_slug["board"])
        assert data["checks"] == [{"name": "lint", "doc": template.checks[0].doc,
                                   "doc_sha256": template.checks[0].doc_sha256,
                                   "script_sha256": template.checks[0].script_sha256, "mandatory": True,
                                   "sig": template.checks[0].sig}]
        assert template.checks[0].sig == template_sig.check_sig(
            {k: v for k, v in self.CHECK.items() if k != "_script"}, template.checks[0].script_sha256)
        assert data["consent"] == {"checks": {}}
        sha = lambda s: hashlib.sha256(s.encode()).hexdigest()
        base = data["baseline"]
        assert base["persona"] == sha("# Test Prompt\n")
        assert base["context"] == {"context/notes.md": sha("See /agents/my-agent/config")}
        assert base["setup"] is None and base["user_setup"] == sha("Welcome to my-agent")
        assert base["dashboards"] == {"brief": sha("<h1>my-agent</h1>")}
        assert base["items"] == {"task:daily": sha(template_sig.canonical(
            item_projection("task", {"prompt": "do", "schedule_kind": "cron", "cron": "0 9 * * *",
                                     "interval_seconds": None, "run_at": None, "description": "D"})))}
        # Without a slug there is no baseline (nothing was substituted yet).
        assert "baseline" not in template_to_persistable_dict(template)
        # The record round-trips into items the late-joiner path can use.
        back = load_template_from_dict(json.loads(json.dumps(data)))
        assert back.apps == []
        home = app_item_from_dict(json.loads(json.dumps(app_item_to_dict(by_slug["home"]))), "user")
        assert home.visibility == "user" and home.dir is None and home.sig == by_slug["home"].sig
        # A record from 2.0 that still holds the template's apps gives the
        # template none: its apps moved to their records at the upgrade.
        stale = load_template_from_dict({**json.loads(json.dumps(data)),
                                         "user_apps": [app_item_to_dict(by_slug["home"])],
                                         "consent": {"apps": {"home": {"sig": home.sig, "by": "x"}}}})
        assert stale.apps == []
        assert back.checks[0].name == "lint" and back.checks[0].mandatory is True
        assert back.checks[0].doc_sha256 == template.checks[0].doc_sha256
        # A record written before this format has none of it and still loads.
        old = load_template_from_dict({"slug": "x", "version": "1", "tasks": [], "triggers": [],
                                       "notifications": [], "dashboards": []})
        assert old.apps == [] and old.checks == []


class TestTemplateAppSeeding:
    """Template apps and checks at install and on attach:
    the cold deploy, the
    installer's consent and what it may not cover, late joiners, the
    re-check, the member's own app, the opt-out, removal and re-attach."""

    HOME = {"title": "Home", "egress": ["api.open-meteo.com"],
            "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}
    BOARD = {"title": "Board",
             "actions": [{"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}]}
    LINT = {"name": "lint", "mandatory": True, "judge": {"rubric": "Is it tidy?"}}

    @pytest.fixture(autouse=True)
    def _clean(self):
        from services.apps import app_supervisor
        from services.community import template_app_seeder
        yield
        template_app_seeder._locks.clear()
        template_app_seeder._healed.clear()
        template_app_seeder._failure_told.clear()
        app_supervisor._instances.clear()
        from services.apps import releases
        releases._deploy_locks.clear()

    def _install(self, tmp_path, *, apps=None, user_apps=None, checks=None, consent=True,
                 slug="apptpl", target="app-agent", collaborative=True):
        from services.community.community_agent_installer import (
            install_from_extracted_template,
        )
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        _make_user(ADMIN_SUB, "admin@test.com", "admin")
        tdir = _write_template(tmp_path, slug=slug, apps=apps, user_apps=user_apps, checks=checks,
                               agent_json_extra={"collaborative": collaborative})
        template = load_template_from_dir(tdir)
        app_consent = {a.slug: a.sig for a in template.apps} if consent else None
        check_consent = {c.name: c.sig for c in template.checks} if consent else None
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"mcps": []})), \
                patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
                patch("services.notifications.notification_manager.fire_notification",
                      new=AsyncMock()):
            return asyncio.run(install_from_extracted_template(
                template=template, target_slug=target, installer_user_sub=ADMIN_SUB,
                installer_role="admin", source_label="test",
                app_consent=app_consent, check_consent=check_consent,
                consent_by=ADMIN_SUB if consent else ""))

    @staticmethod
    def _seed(agent, sub, slug):
        from services.community import template_app_seeder
        with patch("services.notifications.notification_manager.fire_notification",
                   new=AsyncMock()):
            return asyncio.run(template_app_seeder.seed_user_copy(agent, sub, slug))

    def test_consented_install_seeds_cold_and_approved(self, tmp_path, temp_db):
        import config as app_config
        from services.apps import app_supervisor
        from services.checks import documents
        from storage import database as db
        result = self._install(tmp_path, apps={"board": self.BOARD},
                               user_apps={"home": self.HOME}, checks={"lint": self.LINT})
        assert result["seeded_apps"]["seeded"] == ["board"]
        assert result["seeded_apps"]["user"] == ["home"]
        assert result["seeded_apps"]["pending"] == [] and result["seeded_apps"]["failed"] == []
        assert result["seeded_checks"] == {"consented": ["lint"], "offered": [], "failed": []}
        assert result["consent_ignored"] == []
        shared = db.get_app_by_slug("app-agent", "", "board")
        admin = db.get_username_by_sub(ADMIN_SUB)
        own = db.get_app_by_slug("app-agent", admin, "home")
        for row, ref in ((shared, "apptpl:board"), (own, "apptpl:home")):
            assert row["kind"] == "folder" and row["deploy_state"] == "idle"
            assert row["release_path"] and row["pending_release"] == 0
            assert db.app_actions_approved(row) and row["approved_by"] == ADMIN_SUB
            assert row["template_ref"] == ref and not row["hidden"]
        # Cold: no server was started; the seed source is on disk for later
        # members; the check landed mandatory with its provenance.
        assert app_supervisor._instances == {}
        agent_dir = app_config.get_agent_dir("app-agent")
        assert (agent_dir / "config/community/user-apps/home/client/index.html").is_file()
        assert (agent_dir / f"users/{admin}/workspace/apps/home/app.json").is_file()
        checks = {c.name: c for c in documents.load_checks("app-agent")}
        assert checks["lint"].mandatory is True
        assert checks["lint"].updated_by == "template:apptpl@1.0.0"
        assert (agent_dir / "config/checks/lint/check.json").is_file()

    def test_without_consent_everything_waits(self, tmp_path, temp_db):
        from services.checks import documents
        from storage import database as db
        result = self._install(tmp_path, apps={"board": self.BOARD},
                               user_apps={"home": self.HOME}, checks={"lint": self.LINT},
                               consent=False)
        assert result["seeded_apps"]["seeded"] == [] and result["seeded_apps"]["user"] == []
        assert [p["slug"] for p in result["seeded_apps"]["pending"]] == ["board", "home"]
        assert all("no consent" in p["reason"] for p in result["seeded_apps"]["pending"])
        assert result["seeded_checks"]["offered"] == ["lint"]
        admin = db.get_username_by_sub(ADMIN_SUB)
        for row in (db.get_app_by_slug("app-agent", "", "board"),
                    db.get_app_by_slug("app-agent", admin, "home")):
            assert row["deploy_state"] == "pending" and row["pending_release"] == 1
            assert not db.app_actions_approved(row) and row["template_ref"]
        assert documents.load_checks("app-agent")[0].mandatory is False

    def test_a_wrong_signature_is_ignored_not_approved(self, tmp_path, temp_db):
        from services.community.community_agent_installer import (
            install_from_extracted_template,
        )
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        from storage import database as db
        _make_user(ADMIN_SUB, "admin@test.com", "admin")
        tdir = _write_template(tmp_path, slug="sigtpl", user_apps={"home": self.HOME},
                               agent_json_extra={"collaborative": False, "default_scope": "user"})
        template = load_template_from_dir(tdir)
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"mcps": []})), \
                patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
                patch("services.notifications.notification_manager.fire_notification",
                      new=AsyncMock()):
            result = asyncio.run(install_from_extracted_template(
                template=template, target_slug="sig-agent", installer_user_sub=ADMIN_SUB,
                installer_role="admin", source_label="test",
                app_consent={"home": "stale"}, consent_by=ADMIN_SUB))
        assert result["consent_ignored"] == ["app:home"]
        row = db.get_app_by_slug("sig-agent", db.get_username_by_sub(ADMIN_SUB), "home")
        assert row["deploy_state"] == "pending" and not db.app_actions_approved(row)

    def test_an_edited_stored_copy_is_not_approved_by_the_consent(self, tmp_path, temp_db):
        # The per-user seed source lives under /config, which a manager's
        # session writes: an edit after the install (here an owner-only file
        # write and a new egress host) must wait on the late joiner's card,
        # never ride the installer's consent.
        import json as _json

        import config as app_config
        from services.community import template_app_seeder
        from storage import database as db
        self._install(tmp_path, user_apps={"home": self.HOME})
        src = app_config.get_agent_dir("app-agent") / "config/community/user-apps/home/app.json"
        doc = _json.loads(src.read_text())
        doc["egress"] = ["api.open-meteo.com", "evil.example.com"]
        doc["files"] = {"read": ["workspace/"], "write": ["workspace/"]}
        src.write_text(_json.dumps(doc))
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        status, detail = self._seed("app-agent", "bob-sub", "home")
        row = db.get_app_by_slug("app-agent", db.get_username_by_sub("bob-sub"), "home")
        assert status == "pending" and detail == template_app_seeder.COPY_CHANGED
        assert not db.app_actions_approved(row) and not row.get("approved_by")

    def test_a_copy_that_keeps_failing_is_told_once(self, tmp_path, temp_db):
        # The heal retries a missing copy every minute: its failure reaches
        # the member and the managers once, not on every retry.
        from services.community import template_app_seeder
        from storage import database as db
        self._install(tmp_path, user_apps={"home": self.HOME})
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        notes = AsyncMock()
        with patch("services.apps.app_blueprints.import_folder",
                   new=AsyncMock(side_effect=RuntimeError("MCP x not available"))), \
                patch("services.notifications.notification_manager.fire_notification", new=notes):
            for _ in range(3):
                status, _detail = asyncio.run(template_app_seeder.seed_user_copy("app-agent", "bob-sub", "home"))
                assert status == "failed"
        told = {c.kwargs["target"] for c in notes.call_args_list}
        assert "bob-sub" in told and notes.call_count == len(told)

    def test_a_refused_copy_names_the_fail_rows_only(self, tmp_path, temp_db):
        # The static checks warn on words and colours too; the reason a
        # person reads names what refused the seed, never the warnings.
        from services.apps import app_deploy
        from services.community import template_app_seeder
        from storage import database as db
        self._install(tmp_path, user_apps={"home": self.HOME})
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        refused = {"status": app_deploy.RESULT_REFUSED, "findings": [
            {"rule": "words.dash", "severity": "warn", "message": "A dash breaks this sentence."},
            {"rule": "server.secret", "severity": "fail", "message": "This looks like a key or a password."},
            {"rule": "client.palette", "severity": "warn", "message": "text-red-500 is a fixed colour."}]}
        with patch("services.apps.app_blueprints.import_folder", new=AsyncMock(return_value=refused)), \
                patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
            status, detail = asyncio.run(template_app_seeder.seed_user_copy("app-agent", "bob-sub", "home"))
        assert (status, detail) == ("failed", "This looks like a key or a password.")
        assert template_app_seeder._refusal_reason({"findings": [{"severity": "warn", "message": "x"}]}) == "refused"

    def test_owner_only_copies_wait_for_their_owner(self, tmp_path, temp_db):
        from storage import database as db
        manifest = {"title": "Tasks", "actions": [
            {"id": "go", "label": "Go", "type": "fire_task", "task": "report"}],
            "_blueprint": {"format": 1, "tasks": [{"slug": "report", "description": "R", "prompt": "do"}]}}
        result = self._install(tmp_path, user_apps={"home": manifest})
        # The installer IS the owner of their own copy: approved.
        assert result["seeded_apps"]["user"] == ["home"]
        admin = db.get_username_by_sub(ADMIN_SUB)
        assert db.app_actions_approved(db.get_app_by_slug("app-agent", admin, "home"))
        # A later member's copy waits on that member's card.
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        assert self._seed("app-agent", "bob-sub", "home") == ("pending", "the owner approves this app on their own card")
        row = db.get_app_by_slug("app-agent", db.get_username_by_sub("bob-sub"), "home")
        assert row["deploy_state"] == "pending" and row["template_ref"] == "apptpl:home"
        dyn = db.find_template_task("app-agent", "home__report", "bob-sub")
        assert dyn and dyn["scope"] == "user" and dyn["created_by"] == "bob-sub"

    def test_late_joiner_seeded_from_the_persisted_consent(self, tmp_path, temp_db):
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db
        self._install(tmp_path, user_apps={"home": self.HOME})
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        # The hook only queues (no worker runs in a test); the seed itself:
        counts = on_user_added_to_agent("app-agent", "bob-sub", "viewer")
        assert counts["apps"] == 0
        status, detail = self._seed("app-agent", "bob-sub", "home")
        assert status == "seeded", detail
        bob = db.get_username_by_sub("bob-sub")
        row = db.get_app_by_slug("app-agent", bob, "home")
        assert row["owner_sub"] == "bob-sub" and db.app_actions_approved(row)
        assert row["approved_by"] == ADMIN_SUB and row["release_path"]
        assert self._seed("app-agent", "bob-sub", "home") == ("exists", "already seeded")
        # The consent keeps the reach it was given with: the installer, an
        # admin then, covers a new member's copy after being demoted, and the
        # copy records no role.
        _make_user("carol-sub", "carol@test.com")
        db.add_user_agent("carol-sub", "app-agent", "viewer", "test")
        db.upsert_user(ADMIN_SUB, "admin@test.com", "admin", "member")
        status, detail = self._seed("app-agent", "carol-sub", "home")
        assert status == "seeded", detail
        carol = db.get_app_by_slug("app-agent", db.get_username_by_sub("carol-sub"), "home")
        assert db.app_actions_approved(carol) and (carol["approved_by"], carol["approved_role"]) == (ADMIN_SUB, "")
        assert db.app_actions_approved(db.get_app_by_slug("app-agent", bob, "home"))

    def test_own_app_opt_out_removal_and_reattach(self, tmp_path, temp_db):
        import config as app_config
        from services.apps import app_lifecycle
        from services.community import template_app_seeder
        from storage import database as db
        self._install(tmp_path, user_apps={"home": self.HOME})
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        bob = db.get_username_by_sub("bob-sub")
        agent_dir = app_config.get_agent_dir("app-agent")
        # A folder of the member's own under that name is never touched.
        own = agent_dir / f"users/{bob}/workspace/apps/home"
        own.mkdir(parents=True)
        assert self._seed("app-agent", "bob-sub", "home")[0] == "kept"
        own.rmdir()
        assert self._seed("app-agent", "bob-sub", "home")[0] == "seeded"
        row = db.get_app_by_slug("app-agent", bob, "home")
        # A purge keeps the row hidden as the opt-out; no seed recreates it.
        out = asyncio.run(app_lifecycle.purge(row))
        assert out["opted_out"] is True
        parked = db.get_app_by_slug("app-agent", bob, "home")
        assert parked["hidden"] and parked["template_state"] == "opted_out"
        assert parked["release_path"] == "" and not own.exists()
        assert self._seed("app-agent", "bob-sub", "home") == ("exists", "opted out")
        assert template_app_seeder.heal_missing("app-agent", "bob-sub", bob) == 0
        # The restore brings it back from the stored copy, approved.
        with patch("services.notifications.notification_manager.fire_notification",
                   new=AsyncMock()):
            res = asyncio.run(template_app_seeder.restore(parked))
        assert res["status"] == "ok" and res["restored"] == "brought back from the stored copy"
        back = db.get_app_by_slug("app-agent", bob, "home")
        assert not back["hidden"] and back["template_state"] == "" and db.app_actions_approved(back)
        # A membership removal parks it; a re-attach restores it.
        assert asyncio.run(template_app_seeder.on_user_removed("app-agent", "bob-sub")) == 1
        gone = db.get_app_by_slug("app-agent", bob, "home")
        assert gone["hidden"] and gone["template_state"] == "removed"
        assert self._seed("app-agent", "bob-sub", "home") == ("restored", "back after a membership removal")
        assert not db.get_app_by_slug("app-agent", bob, "home")["hidden"]

    def test_blueprint_triggers_seed_one_per_copy(self, tmp_path, temp_db):
        """A template app's blueprint triggers:
        one trigger per copy owned by its member (the agent's
        for a shared app), aimed at the copy, waiting with a pending copy;
        a slug the member already uses skips the trigger and tells them; a
        membership removal pauses it and the re-attach resumes it, a pause
        of the member's own stays; a purge detaches it and the restore
        re-attaches it."""
        from api.events.triggers import trigger_webhook_path
        from services.apps import app_handlers, app_lifecycle
        from services.community import template_app_seeder
        from services.scheduler import trigger_manager
        from storage import database as db
        from storage.automation import trigger_store
        wake = {"handlers": {"on_trigger": ["ping"]},
                "_blueprint": {"triggers": [{"slug": "ping", "handler": "ping", "description": "Ping"}]}}
        self._install(tmp_path, apps={"board": {**self.BOARD, **wake}}, user_apps={"home": {**self.HOME, **wake}})
        admin = db.get_username_by_sub(ADMIN_SUB)
        own = db.get_app_by_slug("app-agent", admin, "home")
        shared = db.get_app_by_slug("app-agent", "", "board")
        # The installer's own copy is theirs to approve: live, its trigger
        # aimed at it; the shared app's trigger is the agent's.
        assert db.app_actions_approved(own)
        mine = trigger_store.find_template_trigger("app-agent", "home__ping", ADMIN_SUB)
        assert mine and mine["scope"] == "user" and mine["created_by"] == ADMIN_SUB
        assert mine["app_id"] == own["id"] and mine["handler"] == "ping" and mine["enabled"]
        assert mine["slug"] == "home-ping" and mine["name"] == "Ping"
        assert mine["community_template"] == "apptpl" and mine["community_template_item_slug"] == "home__ping"
        assert trigger_webhook_path(mine) == f"/v1/webhooks/user/{admin}/home-ping"
        theirs = trigger_store.find_template_trigger("app-agent", "board__ping")
        assert theirs and theirs["scope"] == "agent" and theirs["app_id"] == shared["id"]
        assert trigger_webhook_path(theirs) == "/v1/webhooks/agent/app-agent/board-ping"
        # A member's copy carries a handler, so it waits for their approval;
        # its trigger exists from the seed and a fire waits with it.
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        bob = db.get_username_by_sub("bob-sub")
        assert self._seed("app-agent", "bob-sub", "home")[0] == "pending"
        row = db.get_app_by_slug("app-agent", bob, "home")
        bobs = trigger_store.find_template_trigger("app-agent", "home__ping", "bob-sub")
        assert bobs and bobs["created_by"] == "bob-sub" and bobs["app_id"] == row["id"]
        assert app_handlers._precheck(row, {"handler": "ping", "trigger_id": bobs["id"]}) == "unapproved"
        assert self._seed("app-agent", "bob-sub", "home")[0] == "exists"
        assert trigger_store.find_template_trigger("app-agent", "home__ping", "bob-sub")["id"] == bobs["id"]
        # A slug the member already uses: the copy lands, the trigger is
        # skipped and the member is told which.
        _make_user("carol-sub", "carol@test.com")
        db.add_user_agent("carol-sub", "app-agent", "viewer", "test")
        trigger_manager.register_trigger(name="Mine", scope="user", agent="app-agent", created_by="carol-sub",
                                         slug="home-ping", notify_enabled=True, notify_title="t", notify_body="b")
        fired = AsyncMock()
        with patch("services.notifications.notification_manager.fire_notification", new=fired):
            assert asyncio.run(template_app_seeder.seed_user_copy("app-agent", "carol-sub", "home"))[0] == "pending"
        assert trigger_store.find_template_trigger("app-agent", "home__ping", "carol-sub") is None
        titles = [c.args[0] for c in fired.call_args_list]
        assert any("a trigger was not created" in t for t in titles), titles
        # Removal pauses the seeded trigger with the mark; a pause of the
        # member's own is not touched; the re-attach resumes the marked one.
        assert asyncio.run(template_app_seeder.on_user_removed("app-agent", "bob-sub")) == 1
        paused = trigger_store.get_trigger(bobs["id"])
        assert not paused["enabled"] and paused["last_error"] == template_app_seeder.REMOVED_MARK
        assert self._seed("app-agent", "bob-sub", "home")[0] == "restored"
        back = trigger_store.get_trigger(bobs["id"])
        assert back["enabled"] and back["last_error"] == ""
        trigger_store.set_trigger_enabled(bobs["id"], False)
        asyncio.run(template_app_seeder.on_user_removed("app-agent", "bob-sub"))
        assert self._seed("app-agent", "bob-sub", "home")[0] == "restored"
        assert not trigger_store.get_trigger(bobs["id"])["enabled"]
        # A purge detaches the trigger; the restore re-attaches and enables it.
        out = asyncio.run(app_lifecycle.purge(db.get_app_by_slug("app-agent", bob, "home")))
        assert out["opted_out"] is True
        gone = trigger_store.get_trigger(bobs["id"])
        assert gone["app_id"] is None and not gone["enabled"]
        with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
            res = asyncio.run(template_app_seeder.restore(db.get_app_by_slug("app-agent", bob, "home")))
        assert res["triggers"] == {"ping": "reattached"}, res
        again = trigger_store.get_trigger(bobs["id"])
        assert again["app_id"] == db.get_app_by_slug("app-agent", bob, "home")["id"] and again["enabled"]
        assert again["last_error"] == ""

    def test_a_mode_without_personal_apps_seeds_nothing(self, tmp_path, temp_db):
        from storage import database as db
        from storage.pg import get_conn
        self._install(tmp_path, user_apps={"home": self.HOME})
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "app-agent", "viewer", "test")
        from storage.agents import agent_store
        with get_conn() as conn:
            conn.execute("UPDATE agents SET collaborative=FALSE, default_scope='agent' WHERE slug=%s",
                         ("app-agent",))
            conn.commit()
        agent_store._invalidate_cache()
        assert self._seed("app-agent", "bob-sub", "home") == ("skipped", "the agent's mode offers no personal apps")

    def test_the_wizard_consents_to_the_default_template(self, tmp_path, temp_db):
        from services.community.community_agent_installer import install_from_catalog
        from storage import database as db
        _make_user(ADMIN_SUB, "admin@test.com", "admin")
        tdir = _write_template(tmp_path, slug="personal-assistant", user_apps={"home": self.HOME},
                               agent_json_extra={"collaborative": False, "default_scope": "user"})
        # The fetch hands a copy in a folder of its own, which the install removes.
        fetched = tmp_path / "fetched"
        shutil.copytree(tdir, fetched / tdir.name)
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"mcps": [], "agents": []})), \
                patch("services.community.community_agents_catalog.fetch_and_extract_template",
                      new=AsyncMock(return_value=(fetched / tdir.name, None))), \
                patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
                patch("services.notifications.notification_manager.fire_notification",
                      new=AsyncMock()):
            result = asyncio.run(install_from_catalog(
                template_slug="personal-assistant", target_slug="pa", installer_user_sub=ADMIN_SUB,
                installer_role="admin", consent_all=True))
        assert result["seeded_apps"]["user"] == ["home"]
        row = db.get_app_by_slug("pa", db.get_username_by_sub(ADMIN_SUB), "home")
        assert db.app_actions_approved(row) and row["approved_by"] == ADMIN_SUB
        # The catalog's road records the template by its slug: an app's
        # setup.status names it as the community's.
        from services.community.community_persona import template_origin
        from storage.agents import agent_store
        assert template_origin(agent_store.get_agent("pa")) == {"slug": "personal-assistant", "source": "community"}


# ---------------------------------------------------------------------------
# A failed install says what failed in plain words, the cause in the log
# ---------------------------------------------------------------------------

class TestInstallFailures:
    def _refused(self, tdir) -> str:
        from fastapi import HTTPException
        with patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
                pytest.raises(HTTPException) as exc:
            _install_admin(tdir)
        assert exc.value.status_code == 500
        return exc.value.detail

    def test_a_folder_that_cannot_be_made(self, tmp_path, temp_db, caplog):
        tdir = _write_template(tmp_path)
        with patch("services.community.community_agent_installer._create_agent_folder",
                   side_effect=PermissionError(13, "Permission denied", "/srv/agents/demo-agent")), \
                caplog.at_level("ERROR", logger="otodock.community-agent-installer"):
            detail = self._refused(tdir)
        assert detail == "Could not create the agent's files. The server log has the details."
        assert "/srv/agents" not in detail and "/srv/agents/demo-agent" in caplog.text

    def test_a_record_that_cannot_be_saved(self, tmp_path, temp_db, caplog):
        tdir = _write_template(tmp_path)
        with patch("storage.agents.agent_store.create_agent",
                   side_effect=RuntimeError("duplicate key value violates unique constraint")), \
                caplog.at_level("ERROR", logger="otodock.community-agent-installer"):
            detail = self._refused(tdir)
        assert detail == "Could not save the new agent. The server log has the details."
        assert "duplicate key" in caplog.text


# ---------------------------------------------------------------------------
# Pre-flight validation
# ---------------------------------------------------------------------------

class TestPreflight:
    def test_unknown_mcp_blocks_install(self, tmp_path, temp_db):
        from fastapi import HTTPException
        tdir = _write_template(tmp_path, mcps=[{"name": "nonexistent-mcp"}])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ):
            with pytest.raises(HTTPException) as exc:
                _install_admin(tdir)
        assert exc.value.status_code == 400
        assert "missing_mcps" in str(exc.value.detail)

    def test_mcp_in_catalog_passes_preflight(self, tmp_path, temp_db):
        from services.community.community_agent_installer import _preflight_check_mcps
        from services.community.community_agent_template_store import McpRequirement

        with patch(
            "services.community.community_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": [{"name": "future-mcp"}]}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ):
            # Should not raise.
            asyncio.run(_preflight_check_mcps([McpRequirement(name="future-mcp")]))

    def test_an_invalid_catalog_template_lists_its_problems(self, tmp_path, temp_db):
        """A refused catalog template answers the shape the dashboard's
        dialog lists: the sentence in ``message``, every finding in
        ``problems``."""
        from fastapi import HTTPException

        from services.community.community_agent_installer import install_from_catalog
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = tmp_path / "fetched" / "broken-template"
        tdir.mkdir(parents=True)
        with pytest.raises(TemplateValidationError) as loaded:
            load_template_from_dir(tdir)
        with patch("services.community.community_agents_catalog.fetch_registry",
                   new=AsyncMock(return_value={"mcps": [], "agents": []})), \
                patch("services.community.community_agents_catalog.fetch_and_extract_template",
                      new=AsyncMock(return_value=(tdir, None))):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(install_from_catalog(
                    template_slug="broken-template", target_slug="broken",
                    installer_user_sub=ADMIN_SUB, installer_role="admin"))
        assert exc.value.status_code == 400
        detail = exc.value.detail
        assert detail["error"] == "invalid_template"
        assert detail["message"] == f"Invalid catalog template: {loaded.value}"
        assert detail["problems"] == loaded.value.problems and detail["problems"]


# ---------------------------------------------------------------------------
# Slug collision
# ---------------------------------------------------------------------------

class TestSlugCollision:
    def test_propose_free_slug_appends_2(self, temp_db):
        from services.community.community_agent_installer import _propose_free_slug
        from storage.agents import agent_store
        agent_store.create_agent("foo", "Foo")
        assert _propose_free_slug("foo") == "foo-2"

    def test_propose_free_slug_skips_existing_suffix(self, temp_db):
        from services.community.community_agent_installer import _propose_free_slug
        from storage.agents import agent_store
        agent_store.create_agent("foo", "Foo")
        agent_store.create_agent("foo-2", "Foo Two")
        assert _propose_free_slug("foo") == "foo-3"

    def test_install_collision_returns_409_with_suggestion(self, tmp_path, temp_db):
        from fastapi import HTTPException

        from storage.agents import agent_store
        agent_store.create_agent("demo-agent", "Existing")
        tdir = _write_template(tmp_path)
        with pytest.raises(HTTPException) as exc:
            _install_admin(tdir, target_slug="demo-agent")
        assert exc.value.status_code == 409
        detail = exc.value.detail
        assert isinstance(detail, dict)
        assert detail["error"] == "slug_taken"
        assert detail["suggested_slug"] == "demo-agent-2"

    @pytest.mark.parametrize("slug", ["admin", "setup", "System"])
    def test_a_reserved_slug_reads_as_taken_with_creations_sentence(self, tmp_path, temp_db, slug):
        """A template install takes no slug agent creation refuses: the same
        409 a taken slug gets, so the dialog offers the suggestion."""
        from fastapi import HTTPException

        import config as app_config
        tdir = _write_template(tmp_path)
        with pytest.raises(HTTPException) as exc:
            _install_admin(tdir, target_slug=slug)
        assert exc.value.status_code == 409
        detail = exc.value.detail
        assert detail["error"] == "slug_taken"
        assert detail["message"] == f"'{slug.lower()}' is reserved by OtoDock. Pick another ID."
        assert detail["suggested_slug"] == f"{slug.lower()}-2"
        assert not (app_config.AGENTS_DIR / slug.lower()).exists()


# ---------------------------------------------------------------------------
# Admin cascade — all MCPs resolved inline
# ---------------------------------------------------------------------------


class _StubAutoManifest:
    """Stand-in for a parsed MCP manifest with auto assignment_mode."""

    def __init__(self, name: str, skills: list | None = None):
        self.name = name
        self.assignment_mode = "auto"
        self.category = "community"
        self.skills = skills or []
        self.exclude_from: list[str] = []


class TestAdminCascade:
    def test_admin_install_with_only_auto_installed_mcps(self, tmp_path, temp_db):
        """Auto-mode MCP already installed → just enable, no requests created."""
        from storage.mcp import mcp_store

        tdir = _write_template(tmp_path, mcps=[{"name": "auto-mcp"}])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={"auto-mcp": _StubAutoManifest("auto-mcp")},
        ), patch(
            "services.mcp.mcp_registry.get_manifest",
            side_effect=lambda n: _StubAutoManifest("auto-mcp") if n == "auto-mcp" else None,
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            result = _install_admin(tdir)

        assert result["agent_slug"] == "demo-agent"
        assert result["batch_id"] is None
        assert result["created_requests"] == []
        assert result["ready_mcps"] == ["auto-mcp"]
        assert "auto-mcp" in mcp_store.get_manager_enabled_mcps("demo-agent")


# ---------------------------------------------------------------------------
# Manager cascade — batch_id generated, requests pending admin
# ---------------------------------------------------------------------------


class TestManagerCascade:
    def test_manager_install_with_missing_mcp_creates_request(self, tmp_path, temp_db):
        from storage.mcp import mcp_request_store

        tdir = _write_template(tmp_path, mcps=[{"name": "missing-mcp"}])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.community.community_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": [{"name": "missing-mcp"}]}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.mcp.mcp_registry.get_manifest",
            return_value=None,
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            result = _install_admin(
                tdir, installer_sub=MANAGER_SUB, installer_role="manager",
            )

        assert result["batch_id"] is not None
        assert len(result["created_requests"]) == 1
        req = result["created_requests"][0]
        assert req["mcp_name"] == "missing-mcp"
        assert req["status"] == "pending"
        assert req["batch_id"] == result["batch_id"]
        # Confirm it's persisted.
        rows = mcp_request_store.list_requests_by_batch(result["batch_id"])
        assert len(rows) == 1

    def test_manager_install_two_missing_mcps_share_one_batch(self, tmp_path, temp_db):
        from storage.mcp import mcp_request_store

        tdir = _write_template(tmp_path, mcps=[
            {"name": "first-mcp"}, {"name": "second-mcp"},
        ])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.community.community_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": [
                {"name": "first-mcp"}, {"name": "second-mcp"},
            ]}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.mcp.mcp_registry.get_manifest",
            return_value=None,
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            result = _install_admin(
                tdir, installer_sub=MANAGER_SUB, installer_role="manager",
            )

        assert result["batch_id"] is not None
        rows = mcp_request_store.list_requests_by_batch(result["batch_id"])
        assert {r["mcp_name"] for r in rows} == {"first-mcp", "second-mcp"}


# ---------------------------------------------------------------------------
# Template-item seeding
# ---------------------------------------------------------------------------

class TestSeeding:
    def test_seeds_agent_scope_task_from_template(self, tmp_path, temp_db):
        from storage import database as db

        tdir = _write_template(tmp_path, tasks=[{
            "slug": "daily-check", "description": "Daily check",
            "scope": "agent", "prompt": "echo",
            "schedule": {"type": "cron", "cron": "0 8 * * *"},
            "default_state": "paused",
        }])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            _install_admin(tdir)

        tasks = db.list_dynamic_tasks(agent="demo-agent")
        assert len(tasks) == 1
        assert tasks[0]["community_template"] == "demo-template"
        assert tasks[0]["community_template_item_slug"] == "daily-check"
        assert tasks[0]["scope"] == "agent"
        # default_state=paused → enabled=False
        assert tasks[0]["enabled"] is False
        # An agent-scope task follows the platform clock, never the
        # installer's zone (a literal would stop following the setting).
        assert tasks[0]["user_tz"] is None

    def test_seeds_user_scope_task_for_installer(self, tmp_path, temp_db):
        from storage import database as db

        tdir = _write_template(tmp_path, tasks=[{
            "slug": "user-task", "description": "Per-user",
            "scope": "user", "prompt": "echo",
            "schedule": {"type": "cron", "cron": "0 10 * * *"},
            "default_state": "active",
            "auto_create_for_new_users": True,
        }])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            _install_admin(tdir)

        tasks = db.list_dynamic_tasks(agent="demo-agent")
        assert len(tasks) == 1
        assert tasks[0]["scope"] == "user"
        assert tasks[0]["created_by"] == ADMIN_SUB
        assert tasks[0]["enabled"] is True
        # No dashboard has reported the installer's zone: platform clock.
        assert tasks[0]["user_tz"] is None

    def test_seeds_user_scope_task_in_the_installers_zone(self, tmp_path, temp_db):
        """A user-scope task is the installer's own: it takes the zone their
        dashboard reported, like a task they would create themselves."""
        from core.session import session_state
        from storage import database as db

        tdir = _write_template(tmp_path, tasks=[{
            "slug": "user-task", "description": "Per-user",
            "scope": "user", "prompt": "echo",
            "schedule": {"type": "cron", "cron": "0 10 * * *"},
            "default_state": "active",
            "auto_create_for_new_users": True,
        }])
        session_state.set_user_tz(ADMIN_SUB, "Europe/Athens")
        try:
            with patch(
                "services.community.community_agents_catalog.fetch_registry",
                new=AsyncMock(return_value={"mcps": []}),
            ), patch(
                "services.mcp.mcp_registry.get_all_manifests",
                return_value={},
            ), patch(
                "services.notifications.notification_manager.fire_notification",
                new=AsyncMock(),
            ):
                _install_admin(tdir)
        finally:
            session_state._user_tz.pop(ADMIN_SUB, None)

        tasks = db.list_dynamic_tasks(agent="demo-agent")
        assert len(tasks) == 1 and tasks[0]["scope"] == "user"
        assert tasks[0]["user_tz"] == "Europe/Athens"

    def test_seeds_agent_scope_trigger_task_on_the_platform_clock(self, tmp_path, temp_db):
        """The paired task of an agent-scope trigger is seeded with the
        installer's sub as created_by — the zone rule keys on the item's
        scope, so it still lands NULL."""
        from core.session import session_state
        from storage import database as db

        tdir = _write_template(tmp_path, triggers=[{
            "slug": "on-push", "description": "On push",
            "scope": "agent", "prompt": "echo trig",
            "default_state": "active",
        }])
        session_state.set_user_tz(ADMIN_SUB, "Europe/Athens")
        try:
            with patch(
                "services.community.community_agents_catalog.fetch_registry",
                new=AsyncMock(return_value={"mcps": []}),
            ), patch(
                "services.mcp.mcp_registry.get_all_manifests",
                return_value={},
            ), patch(
                "services.notifications.notification_manager.fire_notification",
                new=AsyncMock(),
            ):
                _install_admin(tdir)
        finally:
            session_state._user_tz.pop(ADMIN_SUB, None)

        task = db.find_template_task("demo-agent", "on-push__task")
        assert task and task["task_type"] == "trigger"
        assert task["created_by"] == ADMIN_SUB and task["scope"] == "agent"
        assert task["user_tz"] is None


# ---------------------------------------------------------------------------
# Notification batching
# ---------------------------------------------------------------------------

class TestNotificationBatching:
    def test_batch_create_fires_one_notification_per_admin(self, tmp_path, temp_db):
        """Two missing MCPs in one cascade → one notification per admin, not
        two (per-request notifications are suppressed for batched rows)."""

        fire_mock = AsyncMock()
        tdir = _write_template(tmp_path, mcps=[
            {"name": "missing-a"}, {"name": "missing-b"},
        ])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.community.community_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": [
                {"name": "missing-a"}, {"name": "missing-b"},
            ]}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.mcp.mcp_registry.get_manifest",
            return_value=None,
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=fire_mock,
        ):
            _install_admin(
                tdir, installer_sub=MANAGER_SUB, installer_role="manager",
            )

        # Only one admin in the seed → exactly one notification, with both
        # MCPs in the body. Setup notification fires if setup.md present;
        # template has no setup.md, so this is the only call.
        admin_notifs = [
            call for call in fire_mock.call_args_list
            if call.kwargs.get("target") == ADMIN_SUB
        ]
        assert len(admin_notifs) == 1
        body = admin_notifs[0].kwargs["body"]
        assert "missing-a" in body
        assert "missing-b" in body


# ---------------------------------------------------------------------------
# Cascade cleanup invariants under template-seeded items
# ---------------------------------------------------------------------------

class TestSeededCleanupInvariants:
    def test_delete_agent_removes_seeded_items(self, tmp_path, temp_db):
        from storage import database as db
        from storage.agents import agent_store

        tdir = _write_template(tmp_path, tasks=[{
            "slug": "smoke-task", "description": "x", "scope": "agent",
            "prompt": "echo",
            "schedule": {"type": "cron", "cron": "0 8 * * *"},
        }])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            _install_admin(tdir, target_slug="doomed-agent")

        assert len(db.list_dynamic_tasks(agent="doomed-agent")) == 1
        agent_store.delete_agent("doomed-agent")
        assert db.list_dynamic_tasks(agent="doomed-agent") == []


# ---------------------------------------------------------------------------
# On_user_added_to_agent hook (catalog-aware seeding)
# ---------------------------------------------------------------------------

def _install_with_user_items(tmp_path, *, default_for_new_users=None, agent_json_extra=None):
    """Helper: install a template that declares ALL three user-scope items.

    Returns the installed agent_slug. ADMIN_SUB is the installer/manager.
    """
    agent_json_extras = dict(agent_json_extra or {})
    if default_for_new_users is not None:
        agent_json_extras["default_for_new_users"] = default_for_new_users

    tdir = _write_template(
        tmp_path,
        slug="hooktpl",
        tasks=[{
            "slug": "user-task", "description": "Per-user task",
            "scope": "user", "prompt": "echo task",
            "schedule": {"type": "cron", "cron": "0 9 * * *"},
            "default_state": "paused",
            "auto_create_for_new_users": True,
        }],
        triggers=[{
            "slug": "user-trig", "description": "Per-user trigger",
            "scope": "user", "prompt": "echo trig",
            "default_state": "paused",
            "auto_create_for_new_users": True,
        }],
        notifications=[{
            "slug": "user-notif", "title": "Per-user notification",
            "body": "body", "scope": "user",
            "schedule": {"type": "cron", "cron": "0 12 * * *"},
            "default_state": "active",
            "auto_create_for_new_users": True,
        }],
    )
    # Patch the agent.json with optional default_for_new_users block.
    if agent_json_extras:
        agent_json_path = tdir / "agent.json"
        existing = json.loads(agent_json_path.read_text())
        existing.update(agent_json_extras)
        agent_json_path.write_text(json.dumps(existing))

    with patch(
        "services.community.community_agents_catalog.fetch_registry",
        new=AsyncMock(return_value={"mcps": []}),
    ), patch(
        "services.mcp.mcp_registry.get_all_manifests",
        return_value={},
    ), patch(
        "services.notifications.notification_manager.fire_notification",
        new=AsyncMock(),
    ):
        _install_admin(tdir, target_slug="hook-agent")
    return "hook-agent"


def _make_user(sub: str, email: str, role: str = "member") -> None:
    """Insert a minimal users row directly so add_user_agent's FK clears."""
    from storage import database as db
    # Use upsert_user — covers both fresh creation and re-runs.
    db.upsert_user(sub, email, email.split("@")[0], role)


class TestUserJoinHook:
    """``on_user_added_to_agent`` re-seeds per-user template items
    when a user is attached to a community-template agent after install."""

    def test_persists_template_data_at_install_time(self, tmp_path, temp_db):
        from storage.agents import agent_store
        agent_slug = _install_with_user_items(tmp_path)
        data = agent_store.get_community_template_data(agent_slug)
        assert data is not None
        assert data["slug"] == "hooktpl"
        assert len(data["tasks"]) == 1
        assert len(data["triggers"]) == 1
        assert len(data["notifications"]) == 1

    def test_hook_seeds_items_for_late_joiner(self, tmp_path, temp_db):
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db

        agent_slug = _install_with_user_items(tmp_path)
        _make_user("user-bob", "bob@example.com")
        db.add_user_agent("user-bob", agent_slug, "viewer", "system")

        counts = on_user_added_to_agent(agent_slug, "user-bob", "viewer")
        assert counts == {"tasks": 1, "triggers": 1, "notifications": 1, "dashboards": 0, "apps": 0, "user_setup": 0}

        # bob owns: the user-task itself + the trigger's paired task
        # (trigger model spawns a dynamic_tasks row with
        # task_type='trigger' alongside the trigger row). Filter to the
        # standalone user-task by its template slug.
        bob_user_tasks = [
            t for t in db.list_dynamic_tasks(agent=agent_slug)
            if t["created_by"] == "user-bob"
            and t["scope"] == "user"
            and t["community_template_item_slug"] == "user-task"
        ]
        assert len(bob_user_tasks) == 1

    def test_hook_is_idempotent(self, tmp_path, temp_db):
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db

        agent_slug = _install_with_user_items(tmp_path)
        _make_user("user-bob", "bob@example.com")
        db.add_user_agent("user-bob", agent_slug, "viewer", "system")

        first = on_user_added_to_agent(agent_slug, "user-bob", "viewer")
        second = on_user_added_to_agent(agent_slug, "user-bob", "viewer")
        # First call seeds, second call sees the unique-index conflict and
        # returns 0 across the board.
        assert first == {"tasks": 1, "triggers": 1, "notifications": 1, "dashboards": 0, "apps": 0, "user_setup": 0}
        assert second == {"tasks": 0, "triggers": 0, "notifications": 0, "dashboards": 0, "apps": 0, "user_setup": 0}

    def test_hook_respects_role_filter(self, tmp_path, temp_db):
        """Item with ``roles: ["manager"]`` is NOT seeded for a viewer."""
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db

        tdir = _write_template(tmp_path, slug="rolefilter", tasks=[{
            "slug": "mgr-only", "description": "Manager-only",
            "scope": "user", "prompt": "echo",
            "schedule": {"type": "cron", "cron": "0 9 * * *"},
            "default_state": "paused",
            "auto_create_for_new_users": True,
            "roles": ["manager"],
        }])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            _install_admin(tdir, target_slug="role-agent")

        _make_user("user-viewer", "viewer@example.com")
        db.add_user_agent("user-viewer", "role-agent", "viewer", "system")
        counts = on_user_added_to_agent("role-agent", "user-viewer", "viewer")
        assert counts == {"tasks": 0, "triggers": 0, "notifications": 0, "dashboards": 0, "apps": 0, "user_setup": 0}

        _make_user("user-mgr", "mgr@example.com")
        db.add_user_agent("user-mgr", "role-agent", "manager", "system")
        mgr_counts = on_user_added_to_agent("role-agent", "user-mgr", "manager")
        assert mgr_counts["tasks"] == 1

    def test_hook_noop_for_non_community_agent(self, tmp_path, temp_db):
        """Agents not installed from a template have no template_data; hook
        returns empty counts without raising."""
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage.agents import agent_store

        agent_store.create_agent("native-agent", "Native Agent")
        counts = on_user_added_to_agent("native-agent", "user-anon", "viewer")
        assert counts == {"tasks": 0, "triggers": 0, "notifications": 0, "dashboards": 0, "apps": 0, "user_setup": 0}

    def test_hook_skips_auto_create_for_new_users_false(self, tmp_path, temp_db):
        """Items where ``auto_create_for_new_users=False`` are NOT seeded for
        late joiners (only the installer's items at install time)."""
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db

        tdir = _write_template(tmp_path, slug="noauto", tasks=[{
            "slug": "no-auto", "description": "Don't auto-create",
            "scope": "user", "prompt": "echo",
            "schedule": {"type": "cron", "cron": "0 9 * * *"},
            "default_state": "paused",
            "auto_create_for_new_users": False,
        }])
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            _install_admin(tdir, target_slug="noauto-agent")
        _make_user("user-late", "late@example.com")
        db.add_user_agent("user-late", "noauto-agent", "manager", "system")
        counts = on_user_added_to_agent("noauto-agent", "user-late", "manager")
        assert counts["tasks"] == 0

    def test_install_writes_default_for_new_users_role(self, tmp_path, temp_db):
        from storage.agents import agent_store
        agent_slug = _install_with_user_items(
            tmp_path,
            default_for_new_users={"enabled": True, "role": "viewer"},
        )
        agent = agent_store.get_agent(agent_slug)
        assert agent["default_for_new_users_role"] == "viewer"

    def test_a_shared_only_template_keeps_no_below_editor_default(self, tmp_path, temp_db):
        from storage.agents import agent_store
        agent_slug = _install_with_user_items(
            tmp_path,
            default_for_new_users={"enabled": True, "role": "viewer"},
            agent_json_extra={"collaborative": False, "default_scope": "agent"},
        )
        agent = agent_store.get_agent(agent_slug)
        assert agent["collaborative"] is False and agent["default_scope"] == "agent"
        assert agent["default_for_new_users_role"] == ""

    def test_install_default_for_new_users_disabled_keeps_empty(self, tmp_path, temp_db):
        from storage.agents import agent_store
        agent_slug = _install_with_user_items(
            tmp_path,
            default_for_new_users={"enabled": False},
        )
        agent = agent_store.get_agent(agent_slug)
        assert agent["default_for_new_users_role"] == ""

    def test_invalid_default_role_rejected_at_load(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, slug="badrole")
        agent_json_path = tdir / "agent.json"
        existing = json.loads(agent_json_path.read_text())
        existing["default_for_new_users"] = {"enabled": True, "role": "owner"}
        agent_json_path.write_text(json.dumps(existing))
        with pytest.raises(TemplateValidationError, match="default_for_new_users"):
            load_template_from_dir(tdir)

    def test_core_mcps_field_parses_and_validates(self, tmp_path, temp_db):
        """``core_mcps``: absent → "all" (the default install behavior);
        "none" round-trips; anything else is a schema violation."""
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, slug="coreopt")
        assert load_template_from_dir(tdir).core_mcps == "all"

        agent_json_path = tdir / "agent.json"
        existing = json.loads(agent_json_path.read_text())
        existing["core_mcps"] = "none"
        agent_json_path.write_text(json.dumps(existing))
        assert load_template_from_dir(tdir).core_mcps == "none"

        existing["core_mcps"] = "most"
        agent_json_path.write_text(json.dumps(existing))
        with pytest.raises(TemplateValidationError, match="core_mcps"):
            load_template_from_dir(tdir)


# ---------------------------------------------------------------------------
# Skill packages (skills.json)
# ---------------------------------------------------------------------------

class TestSkillPackages:
    @pytest.fixture(autouse=True)
    def _theme_factory_not_installed(self, monkeypatch):
        """Pin the installed-package view so these tests don't depend on
        whether the registry happens to have been scanned in this process.

        The repo ships a REAL ``mcps/skills/theme-factory`` and ``MCPS_DIR``
        points at the repo, so any earlier test that triggers
        ``mcp_registry.scan_manifests()`` — the skills installer calls it —
        registers theme-factory as genuinely INSTALLED for the rest of the
        worker. Every test in this class asserts on the package NOT being
        installed yet, so they passed alone and failed whenever xdist put a
        scanning test in the same worker first. (Root-caused 2026-08-16; the
        symptom was two tests flapping in full-suite runs.)

        Only theme-factory is removed — the rest of the registry view stays
        real, so nothing else silently changes shape. BOTH readers are
        covered: the preflight asks ``get_all_manifests``, the cascade asks
        ``get_manifest`` per package. A test that patches ``get_manifest``
        itself still wins inside its own ``with`` block.
        """
        from services.mcp import mcp_registry
        real_all = mcp_registry.get_all_manifests
        real_one = mcp_registry.get_manifest

        def _without_theme_factory():
            return {k: v for k, v in real_all().items() if k != "theme-factory"}

        def _one(name):
            return None if name == "theme-factory" else real_one(name)

        monkeypatch.setattr(mcp_registry, "get_all_manifests",
                            _without_theme_factory)
        monkeypatch.setattr(mcp_registry, "get_manifest", _one)

    def test_skills_json_validation(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, skills=[{"name": "theme-factory"}])
        template = load_template_from_dir(tdir)
        assert [r.name for r in template.skill_packages] == ["theme-factory"]
        assert template.skill_packages[0].skills == []

        bad = _write_template(tmp_path, slug="bad-skills")
        (bad / "skills.json").write_text(json.dumps({"required": [{"skills": []}]}))
        with pytest.raises(TemplateValidationError, match="name"):
            load_template_from_dir(bad)

    def test_preflight_unknown_package_fails(self, tmp_path, temp_db):
        from fastapi import HTTPException
        tdir = _write_template(tmp_path, skills=[{"name": "no-such-package"}])
        with patch(
            "services.community.community_catalog.fetch_skills_registry",
            new=AsyncMock(return_value={"skills": []}),
        ):
            with pytest.raises(HTTPException) as exc:
                _install_admin(tdir)
        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == "missing_skills"

    def test_preflight_manager_queues_skill_requests(self, tmp_path, temp_db):
        """Request-flow parity (2026-08-27): a manager installing a template
        whose package is only in the catalog gets the AGENT plus a queued
        ``kind: "skill"`` request per missing package — not the old
        ``skills_require_admin`` hard-fail."""
        from storage.mcp import mcp_request_store
        tdir = _write_template(tmp_path, skills=[{"name": "theme-factory"}])
        with patch(
            "services.community.community_catalog.fetch_skills_registry",
            new=AsyncMock(return_value={"skills": [{"name": "theme-factory"}]}),
        ), patch(
            "services.mcp.mcp_registry.get_manifest", return_value=None,
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            result = _install_admin(tdir, target_slug="mgr-skills-agent",
                                    installer_sub="user-manager",
                                    installer_role="manager")
        reqs = result["skill_packages"]["requested"]
        assert [r["mcp_name"] for r in reqs] == ["theme-factory"]
        assert reqs[0]["kind"] == "skill"
        assert result["skill_packages"]["ready"] == []
        row = mcp_request_store.get_request(reqs[0]["id"])
        assert row["status"] == "pending" and row["kind"] == "skill"
        # The queued request keeps the install batch alive for the
        # one-collapsed-notification flow.
        assert result.get("batch_id")

    def test_admin_cascade_installs_assigns_and_seeds(self, tmp_path, temp_db):
        from types import SimpleNamespace

        from storage.mcp import mcp_store
        tdir = _write_template(
            tmp_path, skills=[{"name": "theme-factory", "skills": ["theme-factory"]}],
        )
        skill = SimpleNamespace(
            id="theme-factory", default_exclude_from=[],
        )
        pkg_manifest = SimpleNamespace(
            name="theme-factory", skills=[skill],
            server=SimpleNamespace(runtime="none"),
        )
        install_mock = AsyncMock(return_value={"status": "installed"})
        # get_manifest: None on the cascade's first probe (not installed),
        # the package manifest afterwards (post-install seeding).
        calls = {"n": 0}
        def _get_manifest(name):
            if name != "theme-factory":
                return None
            calls["n"] += 1
            return None if calls["n"] == 1 else pkg_manifest
        with patch(
            "services.community.community_catalog.fetch_skills_registry",
            new=AsyncMock(return_value={"skills": [{"name": "theme-factory"}]}),
        ), patch(
            "services.community.skills_installer.install_skill_package_from_catalog",
            new=install_mock,
        ), patch(
            "services.mcp.mcp_registry.get_manifest", side_effect=_get_manifest,
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            result = _install_admin(tdir, target_slug="skills-agent")
        install_mock.assert_awaited_once()
        assert result["skill_packages"]["ready"] == ["theme-factory"]
        assert result["skill_packages"]["failed"] == []
        # Assignment is what surfaces the package's skills in sessions.
        assert "theme-factory" in mcp_store.get_manager_enabled_mcps("skills-agent")
        rows = mcp_store.get_agent_skills("skills-agent")
        assert any(r["skill_id"] == "theme-factory" for r in rows)

    def test_skill_install_failure_never_aborts_agent(self, tmp_path, temp_db):
        from fastapi import HTTPException as HX

        from storage.agents import agent_store
        tdir = _write_template(
            tmp_path, slug="resilient", skills=[{"name": "theme-factory"}],
        )
        with patch(
            "services.community.community_catalog.fetch_skills_registry",
            new=AsyncMock(return_value={"skills": [{"name": "theme-factory"}]}),
        ), patch(
            "services.community.skills_installer.install_skill_package_from_catalog",
            new=AsyncMock(side_effect=HX(502, "tarball fetch failed")),
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            result = _install_admin(tdir, target_slug="resilient-agent")
        # Agent exists and works; the failure is captured, not fatal.
        assert agent_store.agent_exists("resilient-agent")
        assert result["skill_packages"]["ready"] == []
        assert result["skill_packages"]["failed"][0]["name"] == "theme-factory"


# ---------------------------------------------------------------------------
# Template dashboards (S5)
# ---------------------------------------------------------------------------

class TestDashboardSeeding:
    """Template-shipped app dashboards: shared pins at install, per-user
    pins for the installer + late joiners, idempotent by the pinned_apps
    (agent, username, slug) upsert key. HTML-only v1 (actions '[]')."""

    def _install_dash(self, tmp_path, *, dashboards, dashboard_files,
                      slug="dashtpl", target="dash-agent",
                      installer=ADMIN_SUB):
        from unittest.mock import AsyncMock, patch
        _make_user(ADMIN_SUB, "admin@test.com", "admin")
        tdir = _write_template(
            tmp_path, slug=slug,
            dashboards=dashboards, dashboard_files=dashboard_files,
        )
        with patch(
            "services.community.community_agents_catalog.fetch_registry",
            new=AsyncMock(return_value={"mcps": []}),
        ), patch(
            "services.mcp.mcp_registry.get_all_manifests",
            return_value={},
        ), patch(
            "services.notifications.notification_manager.fire_notification",
            new=AsyncMock(),
        ):
            return _install_admin(tdir, target_slug=target,
                                  installer_sub=installer)

    def test_shared_dashboard_seeded(self, tmp_path, temp_db):
        import config as app_config
        from storage import database as db
        result = self._install_dash(
            tmp_path,
            dashboards=[{"slug": "team-board", "title": "Team Board",
                         "file": "board.html", "visibility": "agent"}],
            dashboard_files={"board.html": "<h1>Board for {agent_slug}</h1>"},
        )
        assert result["seeded_dashboards"] == 1
        row = db.get_app_by_slug("dash-agent", "", "team-board")
        assert row is not None
        assert row["owner_sub"] is None and row["actions"] == "[]"
        assert row["rel_path"] == "workspace/apps/team-board.html"
        agent_dir = app_config.get_agent_dir("dash-agent")
        target = agent_dir / "workspace/apps/team-board.html"
        assert target.is_file()
        # {agent_slug} substituted; late-joiner source copy materialized.
        assert "Board for dash-agent" in target.read_text()
        assert (agent_dir / "config/community/dashboards/team-board.html").is_file()

    def test_user_dashboard_installer_and_late_joiner(self, tmp_path, temp_db):
        import config as app_config
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db
        result = self._install_dash(
            tmp_path,
            dashboards=[{"slug": "my-brief", "file": "brief.html",
                         "visibility": "user"}],
            dashboard_files={"brief.html": "<h1>Brief</h1>"},
        )
        assert result["seeded_dashboards"] == 1
        admin_name = db.get_username_by_sub(ADMIN_SUB)
        assert db.get_app_by_slug("dash-agent", admin_name, "my-brief") is not None
        # Late joiner gets their own copy…
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "dash-agent", "viewer", "test")
        counts = on_user_added_to_agent("dash-agent", "bob-sub", "viewer")
        assert counts["dashboards"] == 1
        bob_name = db.get_username_by_sub("bob-sub")
        row = db.get_app_by_slug("dash-agent", bob_name, "my-brief")
        assert row is not None and row["owner_sub"] == "bob-sub"
        assert (app_config.get_agent_dir("dash-agent")
                / f"users/{bob_name}/workspace/apps/my-brief.html").is_file()
        # …and a re-fire upserts instead of duplicating.
        again = on_user_added_to_agent("dash-agent", "bob-sub", "viewer")
        assert again["dashboards"] == 1
        rows = [a for a in db.list_apps("dash-agent", bob_name)
                if a["slug"] == "my-brief"]
        assert len(rows) == 1

    def test_a_late_joiners_copy_is_never_written_through_a_link(self, tmp_path, temp_db):
        import config as app_config
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db
        self._install_dash(
            tmp_path,
            dashboards=[{"slug": "my-brief", "file": "brief.html", "visibility": "user"}],
            dashboard_files={"brief.html": "<h1>Brief</h1>"},
        )
        agent_dir = app_config.get_agent_dir("dash-agent")
        victim = agent_dir / "workspace" / "victim.html"
        victim.parent.mkdir(parents=True, exist_ok=True)
        victim.write_text("keep")
        _make_user("bob-sub", "bob@test.com")
        db.add_user_agent("bob-sub", "dash-agent", "viewer", "test")
        bob = db.get_username_by_sub("bob-sub")
        apps = agent_dir / "users" / bob / "workspace" / "apps"
        apps.mkdir(parents=True, exist_ok=True)
        (apps / "my-brief.html").unlink(missing_ok=True)
        (apps / "my-brief.html").symlink_to(victim)
        assert on_user_added_to_agent("dash-agent", "bob-sub", "viewer")["dashboards"] == 1
        assert victim.read_text() == "keep" and not (apps / "my-brief.html").is_symlink()
        # A linked folder on the way: nothing written, nothing pinned.
        _make_user("carol-sub", "carol@test.com")
        db.add_user_agent("carol-sub", "dash-agent", "viewer", "test")
        carol = db.get_username_by_sub("carol-sub")
        elsewhere = agent_dir / "workspace" / "elsewhere"
        elsewhere.mkdir()
        carol_ws = agent_dir / "users" / carol / "workspace"
        carol_ws.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(carol_ws / "apps", ignore_errors=True)
        (carol_ws / "apps").symlink_to(elsewhere)
        assert on_user_added_to_agent("dash-agent", "carol-sub", "viewer")["dashboards"] == 0
        assert list(elsewhere.iterdir()) == [] and db.get_app_by_slug("dash-agent", carol, "my-brief") is None
        # A source copy that is a link is not read.
        src = agent_dir / "config" / "community" / "dashboards" / "my-brief.html"
        src.unlink()
        src.symlink_to(victim)
        _make_user("dave-sub", "dave@test.com")
        db.add_user_agent("dave-sub", "dash-agent", "viewer", "test")
        assert on_user_added_to_agent("dash-agent", "dave-sub", "viewer")["dashboards"] == 0

    def test_auto_pin_opt_out_skips_late_joiners(self, tmp_path, temp_db):
        from services.community.community_agent_installer import on_user_added_to_agent
        from storage import database as db
        self._install_dash(
            tmp_path,
            dashboards=[{"slug": "opt", "file": "o.html", "visibility": "user",
                         "auto_pin_for_new_users": False}],
            dashboard_files={"o.html": "<p>o</p>"},
        )
        _make_user("carol-sub", "carol@test.com")
        db.add_user_agent("carol-sub", "dash-agent", "viewer", "test")
        counts = on_user_added_to_agent("dash-agent", "carol-sub", "viewer")
        assert counts["dashboards"] == 0

    def test_validation_mode_and_files(self, tmp_path, temp_db):
        import json as _json

        import pytest as _pytest

        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        # visibility the template's mode doesn't offer → manifest error.
        tdir = _write_template(
            tmp_path, slug="po-tpl",
            dashboards=[{"slug": "x", "file": "x.html", "visibility": "agent"}],
            dashboard_files={"x.html": "<p>x</p>"},
        )
        agent_json = _json.loads((tdir / "agent.json").read_text())
        agent_json.update(collaborative=False, default_scope="user")
        (tdir / "agent.json").write_text(_json.dumps(agent_json))
        with _pytest.raises(TemplateValidationError, match="not offered"):
            load_template_from_dir(tdir)
        # Missing file → manifest error.
        tdir2 = _write_template(
            tmp_path, slug="missing-tpl",
            dashboards=[{"slug": "x", "file": "nope.html"}],
            dashboard_files={},
        )
        with _pytest.raises(TemplateValidationError, match="is missing"):
            load_template_from_dir(tdir2)


def test_the_installer_names_the_agent_as_the_dialog_said(tmp_path, temp_db):
    """The install dialog's display name is the agent's; empty means the
    template's own."""
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    from storage.agents import agent_store
    _make_user(ADMIN_SUB, "admin@test.com", "admin")
    template = load_template_from_dir(_write_template(tmp_path, slug="named-tpl"))
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"mcps": []})), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        for target, name, expect in (("named-a", "  Mine  ", "Mine"), ("named-b", "", "Named Tpl")):
            asyncio.run(install_from_extracted_template(
                template=template, target_slug=target, installer_user_sub=ADMIN_SUB,
                installer_role="admin", source_label="test", display_name=name))
            assert agent_store.get_agent(target)["display_name"] == expect


class TestInstallerManagerRow:
    """The installer's manager row is written atomically under the person's
    row lock (``add_user_agent``), never as a read of every row followed by
    a rewrite of the whole set."""

    def test_manager_installer_gets_an_atomic_row(self, tmp_path, temp_db, monkeypatch):
        from storage import database as db
        _make_user(MANAGER_SUB, "manager@example.com")
        seen: list[tuple] = []
        real_add = db.add_user_agent

        def _add(*args, **kwargs):
            seen.append(args)
            return real_add(*args, **kwargs)

        def _never(*args, **kwargs):
            raise AssertionError("set_user_agents must not run for the installer row")

        monkeypatch.setattr(db, "add_user_agent", _add)
        monkeypatch.setattr(db, "set_user_agents", _never)
        tdir = _write_template(tmp_path, slug="mgr-template")
        _install_admin(tdir, target_slug="mgr-agent", installer_sub=MANAGER_SUB,
                       installer_role="manager")
        assert seen == [(MANAGER_SUB, "mgr-agent", "manager", MANAGER_SUB)]
        assert db.get_user_agent_roles(MANAGER_SUB)["mgr-agent"] == "manager"


# ---------------------------------------------------------------------------
# A template task's own model, engine and notification mode
# ---------------------------------------------------------------------------

def _pinned_task(**over) -> dict:
    return {"slug": "weekly-brief", "description": "Weekly brief", "scope": "agent", "prompt": "brief",
            "schedule": {"type": "cron", "cron": "0 8 * * 1"}, "default_state": "paused", **over}


def _install_pinned(tmp_path, *tasks: dict) -> dict:
    tdir = _write_template(tmp_path, slug="pin-template", tasks=list(tasks))
    with patch(
        "services.community.community_agents_catalog.fetch_registry",
        new=AsyncMock(return_value={"mcps": []}),
    ), patch(
        "services.mcp.mcp_registry.get_all_manifests", return_value={},
    ), patch(
        "services.notifications.notification_manager.fire_notification", new=AsyncMock(),
    ), patch(
        # The engine the new agent gets: the pins below are judged against it.
        "services.engines.subscription_pool.default_execution_layer_for_creator",
        return_value="claude-code-cli",
    ):
        return _install_admin(tdir, target_slug="pin-agent")


def _enabled_model(layer: str) -> str:
    """A model the layer offers, enabled (the test database seeds none)."""
    from storage.billing import subscription_store
    subscription_store.add_model(layer, "pin-test-model", "Pin test model")
    return "pin-test-model"


class TestTaskModeAndTimeout:
    """``permission_mode`` and ``timeout_seconds`` on a template task
    (``services/scheduler/task_fields``, ``permission_modes.stored_mode``):
    a template's task names only what ``edit_task`` itself could set."""

    def test_stored_mode_holds_the_columns_words(self):
        from core.permission_modes import AUTO_REVIEW_MODE, stored_mode
        assert stored_mode(None) == "" and stored_mode("") == "" and stored_mode("dontAsk") == ""
        assert stored_mode("autoReview") == AUTO_REVIEW_MODE
        assert stored_mode("bypassPermissions") is None and stored_mode(1) is None

    def test_clean_timeout_holds_the_bounds(self):
        import json

        from services.scheduler.task_fields import (
            MAX_TIMEOUT_S,
            MIN_TIMEOUT_S,
            clean_timeout,
        )
        from tests._paths import REPO_ROOT
        assert clean_timeout(None) == 600 and clean_timeout("") == 600
        assert clean_timeout(30) == 30 and clean_timeout(86400) == 86400
        assert clean_timeout(29) is None and clean_timeout(86401) is None
        assert clean_timeout("600") is None and clean_timeout(True) is None and clean_timeout(1.5) is None
        # The template's schema states the same bound, for its task and a blueprint's.
        defs = json.loads((REPO_ROOT / "mcps" / "agent-template.schema.json").read_text(encoding="utf-8"))
        found: list[dict] = []

        def _walk(node):
            if isinstance(node, dict):
                found.extend([node["timeout_seconds"]] if isinstance(node.get("timeout_seconds"), dict) else [])
                for value in node.values():
                    _walk(value)
            elif isinstance(node, list):
                for value in node:
                    _walk(value)
        _walk(defs)
        assert len(found) == 2
        assert {(f["minimum"], f["maximum"]) for f in found} == {(MIN_TIMEOUT_S, MAX_TIMEOUT_S)}

    def test_auto_is_refused_on_an_engine_with_no_reviewer(self):
        from services.scheduler import task_fields
        no_review = SimpleNamespace(permission_modes=("ask",))
        with patch("core.session.session_manager.get_layer_capabilities", return_value=no_review), \
                patch("core.session.session_manager.resolve_execution_path", return_value="direct-llm"):
            assert "Auto needs an engine with its own review, and direct-llm has none" in \
                task_fields.mode_problem("agent", None, "autoReview")
            assert task_fields.mode_problem("agent", None, "") == ""
            assert task_fields.mode_problem("agent", None, None) == ""

    def test_the_fields_parse_persist_and_an_old_record_keeps_the_defaults(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            load_template_from_dict,
            load_template_from_dir,
            template_to_persistable_dict,
        )
        tdir = _write_template(tmp_path, slug="mode-parse", tasks=[
            _pinned_task(permission_mode="autoReview", timeout_seconds=1800),
            _pinned_task(slug="plain-task", permission_mode="dontAsk"),
            _pinned_task(slug="bare-task")])
        template = load_template_from_dir(tdir)
        assert [(t.permission_mode, t.timeout_seconds) for t in template.tasks] == \
            [("autoReview", 1800), ("", 600), ("", 600)]
        record = template_to_persistable_dict(template)
        again = load_template_from_dict(record).tasks
        assert [(t.permission_mode, t.timeout_seconds) for t in again] == \
            [("autoReview", 1800), ("", 600), ("", 600)]
        # A record written before these keys existed reads as today's rows.
        for item in record["tasks"]:
            item.pop("permission_mode")
            item.pop("timeout_seconds")
        old = load_template_from_dict(record).tasks
        assert [(t.permission_mode, t.timeout_seconds) for t in old] == [("", 600)] * 3

    @pytest.mark.parametrize(("field", "value", "words"), [
        ("permission_mode", "bypassPermissions", "invalid mode"),
        ("timeout_seconds", 29, "from 30 to 86400"),
        ("timeout_seconds", 86401, "from 30 to 86400"),
    ])
    def test_a_word_or_a_timeout_out_of_bounds_is_refused(self, tmp_path, temp_db, field, value, words):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = _write_template(tmp_path, slug="mode-bad", tasks=[_pinned_task(**{field: value})])
        with pytest.raises(TemplateValidationError, match=words):
            load_template_from_dir(tdir)

    def test_a_mode_and_timeout_reach_the_seeded_row(self, tmp_path, temp_db):
        from storage import database as db
        out = _install_pinned(tmp_path, _pinned_task(permission_mode="autoReview", timeout_seconds=1800))
        assert out["task_pins_dropped"] == []
        row = next(t for t in db.list_dynamic_tasks(agent="pin-agent")
                   if t["community_template_item_slug"] == "weekly-brief")
        assert (row["permission_mode"], row["timeout_seconds"]) == ("autoReview", 1800)

    def test_auto_on_an_engine_with_no_reviewer_is_dropped_and_named(self, tmp_path, temp_db):
        from storage import database as db
        with patch("services.scheduler.task_fields.mode_problem",
                   lambda agent, layer, mode: "It has no reviewer." if mode else ""):
            out = _install_pinned(tmp_path, _pinned_task(permission_mode="autoReview"))
        assert out["task_pins_dropped"] == ["The task 'weekly-brief' runs on Don't Ask. The engine it runs on has no reviewer."]
        row = next(t for t in db.list_dynamic_tasks(agent="pin-agent")
                   if t["community_template_item_slug"] == "weekly-brief")
        assert row["permission_mode"] == ""


class TestTaskPins:
    def test_the_fields_parse_persist_and_read_back_and_an_old_record_has_none(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            load_template_from_dict,
            load_template_from_dir,
            template_to_persistable_dict,
        )
        tdir = _write_template(tmp_path, slug="pin-parse", tasks=[
            _pinned_task(override_model="claude-fable-5-2", layer="claude-code-cli", notification_mode="none"),
            _pinned_task(slug="plain-task")])
        template = load_template_from_dir(tdir)
        pinned, plain = template.tasks
        assert (pinned.override_model, pinned.layer, pinned.notification_mode) == \
            ("claude-fable-5-2", "claude-code-cli", "none")
        assert (plain.override_model, plain.layer, plain.notification_mode) == (None, None, "manual")
        again = load_template_from_dict(template_to_persistable_dict(template)).tasks
        assert [(t.override_model, t.layer, t.notification_mode) for t in again] == \
            [("claude-fable-5-2", "claude-code-cli", "none"), (None, None, "manual")]
        # A record written before 1.9.0 carries none of the three keys.
        record = template_to_persistable_dict(template)
        for item in record["tasks"]:
            for key in ("override_model", "layer", "notification_mode"):
                item.pop(key)
        old = load_template_from_dict(record).tasks
        assert [(t.override_model, t.layer, t.notification_mode) for t in old] == [(None, None, "manual")] * 2

    def test_a_pin_the_agent_runs_and_a_mode_reach_the_row(self, tmp_path, temp_db):
        from services.engines import engine_resolution
        from storage import database as db
        from storage.agents import agent_store
        layer = "claude-code-cli"
        model = _enabled_model(layer)
        out = _install_pinned(tmp_path, _pinned_task(override_model=model, notification_mode="none"))
        agent = agent_store.get_agent("pin-agent")
        assert agent["execution_path"] == layer
        # An installed agent allows every engine, like a created one.
        assert json.loads(agent["execution_paths"]) == engine_resolution.every_engine(layer)
        assert out["task_pins_dropped"] == []
        row = next(t for t in db.list_dynamic_tasks(agent="pin-agent")
                   if t["community_template_item_slug"] == "weekly-brief")
        assert (row["override_model"], row["override_execution_path"], row["notification_mode"]) == \
            (model, "", "none")
        record = agent_store.get_community_template_data("pin-agent")
        assert record["tasks"][0]["override_model"] == model

    def test_a_pair_the_agent_cannot_run_is_dropped_together_and_named(self, tmp_path, temp_db):
        from storage import database as db
        from storage.agents import agent_store
        out = _install_pinned(tmp_path,
                              _pinned_task(override_model="claude-fable-5-2", layer="no-such-engine"),
                              _pinned_task(slug="other-brief", override_model="no-such-model"))
        notes = out["task_pins_dropped"]
        assert len(notes) == 2, notes
        assert notes == [
            "The task 'weekly-brief' runs with no model choice, on its person's own engine "
            "or the agent's default engine. The engine it asks for is not turned on for this agent.",
            "The task 'other-brief' runs with no model choice, on its person's own engine "
            "or the agent's default engine. The model no-such-model is not turned on for any "
            "engine this agent allows.",
        ]
        rows = {t["community_template_item_slug"]: t for t in db.list_dynamic_tasks(agent="pin-agent")}
        # Seeded all the same, on the agent's default.
        for slug in ("weekly-brief", "other-brief"):
            assert (rows[slug]["override_model"], rows[slug]["override_execution_path"]) == ("", "")
        record = agent_store.get_community_template_data("pin-agent")
        assert [(t["override_model"], t["layer"]) for t in record["tasks"]] == [(None, None), (None, None)]

    def test_a_pin_note_names_a_known_engine_and_never_a_blank(self, temp_db, monkeypatch):
        from services.community import community_agent_installer as inst
        from storage.agents import agent_store
        agent_store.create_agent("pin-blank", "Pin blank", execution_path="claude-code-cli")
        assert inst.task_pin_problem("pin-blank", None, "codex-cli") == (
            "OpenAI Codex is not turned on for this agent.")
        monkeypatch.setattr(agent_store, "get_agent", lambda slug: {"execution_path": ""})
        assert inst.task_pin_problem("pin-blank", "no-such-model", None) == (
            "The model no-such-model is not turned on for any engine this agent allows.")

    def test_a_retired_model_pin_runs_on_its_successor(self, tmp_path, temp_db, monkeypatch):
        import config
        from storage import database as db
        from storage.agents import agent_store
        layer = "claude-code-cli"
        model = _enabled_model(layer)
        monkeypatch.setitem(config.MODEL_SUCCESSORS, "retired-test-model", model)
        out = _install_pinned(tmp_path, _pinned_task(override_model="retired-test-model"))
        assert agent_store.get_agent("pin-agent")["execution_path"] == layer
        assert out["task_pins_dropped"] == []
        row = db.list_dynamic_tasks(agent="pin-agent")[0]
        assert row["override_model"] == model

    def test_a_later_seed_drops_a_pin_the_agent_lost_and_never_adds_one(self, tmp_path, temp_db):
        from services.community import community_agent_installer as inst
        from services.community.community_agent_template_store import TaskItem
        item = TaskItem(slug="t", description="", scope="agent", prompt="p", schedule_kind="cron",
                        cron="0 8 * * *", interval_seconds=None, run_at=None, default_state="paused",
                        auto_create_for_new_users=True, roles=None,
                        override_model="no-such-model", layer=None)
        _install_pinned(tmp_path, _pinned_task())
        assert inst._seed_pins(item, "pin-agent") == ("", "")
        plain = TaskItem(**{**item.__dict__, "override_model": None})
        assert inst._seed_pins(plain, "pin-agent") == ("", "")


def test_a_revalidated_empty_template_manifest_comes_from_the_cache(monkeypatch):
    """A template whose agent.json is an empty object is cached like any
    other: once the TTL lapses and the catalog answers 304, the cached
    document is served again, never None."""
    from services.community import community_agents_catalog as cat
    monkeypatch.setattr(cat, "_manifest_cache", {})
    sent: list = []

    async def _get(url, etag):
        sent.append(etag)
        return ({}, "e1", 200) if etag is None else (None, etag, 304)
    monkeypatch.setattr(cat, "_http_get_json", _get)
    assert asyncio.run(cat.fetch_manifest("empty")) == {}
    monkeypatch.setattr(cat, "MANIFEST_CACHE_TTL_SECONDS", -1)
    assert asyncio.run(cat.fetch_manifest("empty")) == {}
    assert sent == [None, "e1"]


class TestToolLimits:
    """``mcps.json`` ``limits`` and ``agent.json`` ``team_account``: parsed,
    refused with a private mode, kept in the persisted record, and written
    as rows at install whether or not the tool is enabled yet."""

    def _template(self, tmp_path, limits, **extra):
        tdir = _write_template(tmp_path, agent_json_extra=extra)
        (tdir / "mcps.json").write_text(json.dumps({"required": [], "limits": limits}))
        return tdir

    def test_limits_parse_into_rows(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            ToolLimit,
            load_template_from_dir,
            template_to_persistable_dict,
        )
        tdir = self._template(tmp_path, {
            "google-workspace": {"runs": ["search_gmail_messages", "list_gmail_labels", "search_gmail_messages"],
                                 "chats": "read_only"},
            "crm": {"chats": ["find"]},
        })
        template = load_template_from_dir(tdir)
        assert template.tool_limits == [
            ToolLimit("google-workspace", "runs", "custom", ["list_gmail_labels", "search_gmail_messages"]),
            ToolLimit("google-workspace", "chats", "read_only", []),
            ToolLimit("crm", "chats", "custom", ["find"]),
        ]
        assert template.team_account is False and template.team_account_floor == "editor"
        kept = template_to_persistable_dict(template)["tool_limits"]
        assert kept[0] == {"mcp": "google-workspace", "governs": "runs", "access": "custom",
                           "functions": ["list_gmail_labels", "search_gmail_messages"]}

    @pytest.mark.parametrize("limits", [
        {"crm": {"outside": "read_only"}},
        {"crm": {"runs": "read_write"}},
        {"crm": {"runs": []}},
        {"crm": {"runs": "all"}},
    ])
    def test_a_limit_outside_the_shape_is_refused(self, tmp_path, temp_db, limits):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = self._template(tmp_path, limits)
        with pytest.raises(TemplateValidationError) as exc:
            load_template_from_dir(tdir)
        assert "mcps.json" in str(exc.value)

    def test_the_team_account_needs_a_collaborative_mode(self, tmp_path, temp_db):
        from services.community.community_agent_template_store import (
            TemplateValidationError,
            load_template_from_dir,
        )
        tdir = self._template(tmp_path, {}, team_account=True, team_account_floor="manager")
        template = load_template_from_dir(tdir)
        assert template.team_account and template.team_account_floor == "manager"
        tdir = _write_template(tmp_path, slug="private-one",
                               agent_json_extra={"team_account": True, "collaborative": False})
        with pytest.raises(TemplateValidationError) as exc:
            load_template_from_dir(tdir)
        assert "team_account" in str(exc.value)
        tdir = _write_template(tmp_path, slug="bad-floor", agent_json_extra={"team_account_floor": "owner"})
        with pytest.raises(TemplateValidationError):
            load_template_from_dir(tdir)

    def test_an_install_writes_the_rows_and_the_agents_columns(self, tmp_path, temp_db):
        from services.community.community_agent_installer import (
            install_from_extracted_template,
        )
        from services.community.community_agent_template_store import (
            load_template_from_dir,
        )
        from storage.agents import agent_store, outside_store
        tdir = self._template(tmp_path, {"google-workspace": {"runs": ["list_gmail_labels"], "chats": "read_only"}},
                              team_account=True, team_account_floor="contributor")
        template = load_template_from_dir(tdir)
        with patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()), \
                patch("services.mcp.mcp_registry.get_all_manifests", return_value={}):
            asyncio.run(install_from_extracted_template(
                template=template, target_slug="limited-install", installer_user_sub=ADMIN_SUB,
                installer_role="admin", source_label="test"))
        assert outside_store.get_tool_picks("limited-install", governs="runs") == {
            "google-workspace": {"access": "custom", "functions": ["list_gmail_labels"], "granted": [], "changed_at": ""}}
        assert outside_store.get_tool_picks("limited-install", governs="chats")["google-workspace"]["access"] == "read_only"
        assert outside_store.get_tool_picks("limited-install") == {}
        row = agent_store.get_agent("limited-install")
        assert row["team_account"] is True and row["team_account_floor"] == "contributor"


def test_a_templates_git_folder_is_never_one_of_its_context_files(tmp_path):
    """Read once, for the install's copy and the update's: a file beneath a
    .git part of a template's context folder is never a context file."""
    from services.community import community_agent_template_store as store
    from tests.mcp.test_catalog_schemas import BASE, _write
    root = _write(tmp_path / "good-one", {**BASE, "context/a.md": "A", "context/.git/config.md": "[core]",
                                          "context/x/.GIT/hooks/post-commit.md": "#!/bin/sh"})
    assert sorted(store.load_template_from_dir(root).context_files) == ["context/a.md"]


def test_a_new_agents_context_is_written_with_no_link_followed(tmp_path, monkeypatch):
    """The template's context lands beneath the new agent's real folder: a
    config folder replaced by a link gets nothing written where it points."""
    from types import SimpleNamespace

    import config as app_config
    from services.community import community_agent_installer as cai
    agents = tmp_path / "agents"
    (agents / "fresh").mkdir(parents=True)
    monkeypatch.setattr(app_config, "AGENTS_DIR", agents)
    template = SimpleNamespace(context_files={"context/a.md": "Hello {agent_slug}"},
                               setup_md="Set up {agent_slug}", user_setup_md="Welcome")
    assert cai._copy_template_context(agents / "fresh", template, "fresh") == (1, True)
    assert (agents / "fresh" / "config" / "context" / "a.md").read_text() == "Hello fresh"
    assert (agents / "fresh" / "config" / "user-setup.md").read_text() == "Welcome"
    stand_in = tmp_path / "stand-in"
    stand_in.mkdir()
    (agents / "other").mkdir()
    (agents / "other" / "config").symlink_to(stand_in)
    with pytest.raises(OSError):
        cai._copy_template_context(agents / "other", template, "other")
    assert list(stand_in.iterdir()) == []


def test_a_cold_catalog_cache_reaches_no_outside_name(monkeypatch, _no_github_or_hosted_relay):
    """Each catalog read with its cache cold meets the suite's stand-in for
    the catalogs' one client, which answers as an install with no network:
    no name of GitHub's is looked up."""
    import httpx

    from services.community import (
        community_agents_catalog as agents_catalog,
        community_catalog,
    )
    for module, name in ((community_catalog, "_registry_cache"), (community_catalog, "_skills_registry_cache"),
                         (agents_catalog, "_registry_cache")):
        monkeypatch.setattr(module, name, type(getattr(module, name))(value=None))
    for module in (community_catalog, agents_catalog):
        monkeypatch.setattr(module, "_manifest_cache", {})
        monkeypatch.setattr(module, "_readme_cache", {})
    reads = (community_catalog.fetch_registry, agents_catalog.fetch_registry,
             lambda: community_catalog.fetch_manifest("github-mcp"),
             lambda: agents_catalog.fetch_manifest("personal-assistant"))
    for read in reads:
        with pytest.raises(httpx.ConnectError, match="the suite reaches no catalog"):
            asyncio.run(read())
    assert asyncio.run(community_catalog.fetch_skills_registry()) == {"skills": [], "catalog_unreachable": True}
    assert _no_github_or_hosted_relay == []

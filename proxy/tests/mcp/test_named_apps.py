"""A template that names its apps (``apps.json``): each app comes from its
catalog entry, held to the pin's release, kind and signature, and the
template carries no copy of it (``community_agent_template_store``,
``community_agents_catalog.fetch_and_extract_template``)."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from tests.mcp.test_community_agent_installer import _write_template

ADMIN = "admin-sub"


def _entry(root: Path, name: str = "hiring-board", *, kind: str = "agent", version: str = "1.0.0",
           title: str = "Hiring board", actions: list | None = None) -> Path:
    folder = root / "apps" / name
    (folder / "app" / "client").mkdir(parents=True)
    (folder / "app" / "app.json").write_text(json.dumps({"title": title, **({"actions": actions} if actions else {})}))
    (folder / "app" / "client" / "index.html").write_text("<p>board</p>")
    (folder / "README.md").write_text("The board.")
    (folder / "entry.json").write_text(json.dumps({"slug": name, "version": version, "kind": kind}))
    return folder


def _pin(folder: Path, **over) -> dict:
    from services.community.community_agent_template_store import load_app_entry
    loaded = load_app_entry(folder)
    return {"name": loaded.slug, "version": loaded.version, "sig": loaded.item.sig, "kind": loaded.kind, **over}


def _naming(tmp_path: Path, pins: list[dict], **kw) -> Path:
    template = _write_template(tmp_path / "catalog", slug="front-desk", **kw)
    (template / "apps.json").write_text(json.dumps({"required": pins}))
    return template


def _load(template: Path, entries: Path | None):
    from services.community.community_agent_template_store import load_template_from_dir
    return load_template_from_dir(template, entries=entries)


def test_a_named_app_comes_from_its_entry(tmp_path):
    from services.community.community_agent_template_store import (
        app_item_from_dict,
        app_item_to_dict,
    )
    folder = _entry(tmp_path / "catalog")
    template = _naming(tmp_path, [_pin(folder, slug="board")])
    (item,) = _load(template, tmp_path / "catalog" / "apps").apps
    assert (item.slug, item.entry, item.version, item.visibility) == ("board", "hiring-board", "1.0.0", "agent")
    assert item.dir == folder / "app" and item.sig == _pin(folder)["sig"]
    back = app_item_from_dict(app_item_to_dict(item), "agent")
    assert (back.entry, back.version) == ("hiring-board", "1.0.0")


@pytest.mark.parametrize("over", [{"version": "1.0.1"}, {"kind": "user"}, {"sig": "0" * 64}, {"name": "gone-board"}])
def test_a_pin_the_catalog_no_longer_gives_refuses_the_template(tmp_path, over):
    from services.community.community_agent_template_store import (
        TemplateValidationError,
    )
    folder = _entry(tmp_path / "catalog")
    template = _naming(tmp_path, [_pin(folder, **over)])
    with pytest.raises(TemplateValidationError) as exc:
        _load(template, tmp_path / "catalog" / "apps")
    name = over.get("name", "hiring-board")
    assert str(exc.value) == f"The app {name} changed in the catalog since this template was published. Try again later."


def test_a_template_that_names_apps_needs_them_fetched(tmp_path):
    from services.community.community_agent_template_store import (
        TemplateValidationError,
    )
    folder = _entry(tmp_path / "catalog")
    template = _naming(tmp_path, [_pin(folder)])
    with pytest.raises(TemplateValidationError):
        _load(template, None)


def test_named_and_carried_apps_share_one_namespace_and_the_mode(tmp_path):
    from services.community.community_agent_template_store import (
        TemplateValidationError,
    )
    folder = _entry(tmp_path / "catalog")
    template = _naming(tmp_path, [_pin(folder)], apps={"hiring-board": {"title": "Carried"}})
    with pytest.raises(TemplateValidationError, match="used by another app"):
        _load(template, tmp_path / "catalog" / "apps")
    member = _entry(tmp_path / "catalog2", "my-board", kind="user")
    template = _naming(tmp_path / "t2", [_pin(member)],
                       agent_json_extra={"collaborative": False, "default_scope": "agent"})
    with pytest.raises(TemplateValidationError, match="not offered by this template's mode"):
        _load(template, tmp_path / "catalog2" / "apps")


def test_the_names_are_read_before_the_template_is(tmp_path):
    from services.community.community_agent_template_store import named_entry_names
    template = _naming(tmp_path, [{"name": "hiring-board"}, {"name": "../x"}, {"name": "hiring-board"}, "x"])
    assert named_entry_names(template) == ["hiring-board"]
    assert named_entry_names(_write_template(tmp_path / "plain", slug="plain")) == []


def _tarball(root: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(root, arcname="OtoDock-community-agents-main")
    return buf.getvalue()


def test_the_fetch_brings_the_named_entries_beside_the_template(tmp_path):
    from services.community import community_agents_catalog as catalog
    folder = _entry(tmp_path / "catalog")
    _entry(tmp_path / "catalog", "other-board")
    _naming(tmp_path, [_pin(folder)])
    with patch.object(catalog, "_fetch_tarball", new=AsyncMock(return_value=(_tarball(tmp_path / "catalog"), None))):
        extracted, _checked = asyncio.run(catalog.fetch_and_extract_template("front-desk"))
    try:
        assert sorted(p.name for p in catalog.entries_beside(extracted).iterdir()) == ["hiring-board"]
        (item,) = _load(extracted, catalog.entries_beside(extracted)).apps
        assert item.entry == "hiring-board"
    finally:
        import shutil
        shutil.rmtree(extracted.parent)


def test_a_named_app_installs_with_its_entry_on_the_record(tmp_path, temp_db):
    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from storage import database as db
    from storage.apps import db_catalog_apps
    db.upsert_user(ADMIN, f"{ADMIN}@named.test", "admin", "admin")
    folder = _entry(tmp_path / "catalog")
    template = _load(_naming(tmp_path, [_pin(folder)]), tmp_path / "catalog" / "apps")
    with patch("services.community.community_agents_catalog.fetch_registry",
               new=AsyncMock(return_value={"mcps": []})), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio.run(install_from_extracted_template(
            template=template, target_slug="desk", installer_user_sub=ADMIN, installer_role="admin",
            source_label="test", app_consent={a.slug: a.sig for a in template.apps}, consent_by=ADMIN))
    record = db_catalog_apps.get("desk", "hiring-board")
    assert (record["template"], record["entry"], record["version"]) == ("front-desk", "hiring-board", "1.0.0")
    assert record["item"]["entry"] == "hiring-board"


def test_a_template_update_keeps_a_named_apps_entry_and_version(tmp_path, temp_db):
    """The template's update writes each app's record again: a named app
    keeps the entry it came from and its own version, never the template's."""
    from types import SimpleNamespace

    from services.community import community_agent_updater
    from storage.agents import agent_store
    from storage.apps import db_catalog_apps
    agent_store.create_agent("desk", "Desk", collaborative=True)
    folder = _entry(tmp_path / "catalog")
    template = _load(_naming(tmp_path, [_pin(folder)]), tmp_path / "catalog" / "apps")
    template.version = "3.0.0"
    db_catalog_apps.upsert("desk", "hiring-board", template="front-desk", entry="hiring-board", kind="agent",
                           version="1.0.0", item={"slug": "hiring-board"}, consent={}, installed_by=ADMIN)
    run = SimpleNamespace(agent="desk", new=template, by_sub=ADMIN)
    record = community_agent_updater._app_records(run, {})["hiring-board"]  # type: ignore[arg-type]
    assert (record["entry"], record["version"]) == ("hiring-board", "1.0.0")


@pytest.mark.parametrize("words, kept", [
    ({}, True),
    ({"kind": "user"}, False),
    ({"visibility": "user"}, False),
    ({"has_server": True}, False),
    ({"platform_min_version": "2.1.0"}, False),
])
def test_a_dialogs_consent_holds_only_where_the_registry_words_are_the_folders(tmp_path, words, kept):
    from services.community import catalog_apps
    folder = _entry(tmp_path / "catalog")
    (item,) = _load(_naming(tmp_path, [_pin(folder)]), tmp_path / "catalog" / "apps").apps
    shown = {"apps": [{"slug": "hiring-board", "visibility": "agent", "has_server": False, **words}]}
    consent = catalog_apps.consent_for_shown(shown, [item], {"hiring-board": item.sig, "other": "s"})
    assert ("hiring-board" in consent) is kept and consent["other"] == "s"


@pytest.mark.parametrize("kind, kept", [("agent", True), ("user", False)])
def test_the_template_install_keeps_a_consent_only_for_what_the_dialog_showed(tmp_path, temp_db, kind, kept):
    """Through the catalog's own road: the registry's template lists its named
    app, the tarball holds both, and a kind the dialog showed that is not the
    folder's leaves the app waiting on its card."""
    from services.community import community_agents_catalog as catalog
    from services.community.community_agent_installer import install_from_catalog
    from storage import database as db
    from storage.apps import db_catalog_apps
    db.upsert_user(ADMIN, f"{ADMIN}@named.test", "admin", "admin")
    folder = _entry(tmp_path / "catalog", actions=[{"id": "me", "label": "Me", "type": "platform",
                                                    "method": "viewer.me"}])
    pin = _pin(folder)
    _naming(tmp_path, [pin])
    registry = {"agents": [{"slug": "front-desk", "version": "1.0.0", "platform_min_version": "0.1.0",
                            "apps": [{"slug": "hiring-board", "visibility": kind, "has_server": False,
                                      "entry": "hiring-board", "sig": pin["sig"]}]}], "mcps": []}
    with patch.object(catalog, "_fetch_tarball", new=AsyncMock(return_value=(_tarball(tmp_path / "catalog"), None))), \
            patch.object(catalog, "fetch_registry", new=AsyncMock(return_value=registry)), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        asyncio.run(install_from_catalog("front-desk", "desk", ADMIN, "admin",
                                         app_consent={"hiring-board": pin["sig"]}, consent_by=ADMIN))
    record = db_catalog_apps.get("desk", "hiring-board")
    assert bool(record["consent"]) is kept
    row = db.get_app_by_slug("desk", "", "hiring-board")
    assert row is not None and db.app_actions_approved(row) is kept

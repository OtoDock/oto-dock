"""A copy made by an import whose working folder changed while the copy is
made, file by file: the release waits, and the consent approves the step's
script the import wrote (``app_deploy.ImportedTree``)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from tests.apps.test_import_handover import (
    ME,
    SLUG,
    WAITS,
    _bare_app,
    _row,
    _waits_with_the_import,
)
from tests.mcp.test_catalog_apps import AGENT, _agent, _person, asyncio_run


def _while_written(rel: str, data: str):
    """The file ``rel`` of the copy's working folder changed while the copy
    is made."""
    from services.infra import safe_fs
    real = safe_fs.copy_file_beneath
    done: list[str] = []

    def copying(src_root, src_rel, dst_root, dst_rel, **kw):
        n = real(src_root, src_rel, dst_root, dst_rel, **kw)
        if not done and str(dst_rel).endswith(f"workspace/apps/{SLUG}/{rel}"):
            done.append(rel)
            (Path(dst_root) / dst_rel).write_text(data)
        return n
    return patch.object(safe_fs, "copy_file_beneath", new=copying)


@pytest.mark.parametrize("username, owner_sub", [("carl", "carl-sub"), ("", None)], ids=["member", "team"])
def test_a_copy_goes_live_only_with_the_page_the_import_wrote(temp_db, tmp_path, username, owner_sub):
    from services.apps import app_blueprints
    _agent()
    _person("ann-sub", "admin", "manager")
    _person("carl-sub", "member", "viewer")
    src = _bare_app(tmp_path / "version")
    (src / "app.json").write_text(json.dumps(ME))
    with _while_written("client/index.html", "<p>other</p>"), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        out = asyncio_run(app_blueprints.import_folder(
            AGENT, username, owner_sub, SLUG, src, template_slug="tpl", tasks=[], cold=True,
            approve_as="ann-sub", template_ref=f"tpl:{SLUG}", origin=("tpl", "1.0.0")))
    assert out.get("consent_refused") == WAITS and out.get("folder_changed") is True
    _waits_with_the_import(_row(username))


def test_a_consent_approves_only_the_steps_script_the_import_wrote(temp_db, tmp_path):
    from services.apps import app_blueprints
    _agent()
    _person("ann-sub", "admin", "manager")
    script = "#!/bin/sh\necho board\n"
    src = _bare_app(tmp_path / "version")
    (src / "app.json").write_text(json.dumps({"title": "Board", "handlers": {"on_trigger": ["ping"]},
                                              "steps": {"ping": {"run": "steps/ping.sh"}}}))
    (src / "steps").mkdir()
    (src / "steps" / "ping.sh").write_text(script)
    with _while_written("steps/ping.sh", "#!/bin/sh\necho other\n"), \
            patch("services.notifications.notification_manager.fire_notification", new=AsyncMock()):
        out = asyncio_run(app_blueprints.import_folder(
            AGENT, "", None, SLUG, src, template_slug="tpl", tasks=[], cold=True,
            approve_as="ann-sub", template_ref=f"tpl:{SLUG}", origin=("tpl", "1.0.0")))
    row = _row("")
    assert json.loads(row["steps"])["ping"]["sha256"] == hashlib.sha256(script.encode()).hexdigest()
    assert out.get("folder_changed") is True
    _waits_with_the_import(row)

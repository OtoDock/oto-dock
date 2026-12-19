"""A scope folder a person re-cased on a computer whose file system folds names
(``Workspace`` for ``workspace``): the program's walk knows the engine home there
by layout's rule for names on that computer, so the CLI's own files under it are
never listed and the merge never scrubs them. On the rig's folding machine, its
program told it runs on a folding computer.
"""

import os
import time

import pytest

from tests.remote.sync_rig import AGENT, REL

pytestmark = pytest.mark.asyncio

V1 = b"the first version"
OWN = b"the CLI's own state on that computer"


@pytest.fixture
def folding_program(monkeypatch):
    from satellite import config as program_config
    monkeypatch.setattr(program_config, "HOST", program_config.of(program_config.DARWIN))


async def test_a_recased_scope_folder_keeps_the_clis_own_files(sync_world, folding_program):
    m = await sync_world.machine(os_name="darwin", folds=True)
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    await sync_world.merge(m, username="alice")
    await sync_world.quiet()
    root = m.agents_dir / AGENT
    (root / "workspace").rename(root / "Workspace")
    own = root / "Workspace" / ".claude" / "notes-of-the-cli.json"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_bytes(OWN)
    old = time.time() - 3600
    os.utime(own, (old, old))
    for _ in range(2):
        await sync_world.merge(m, username="alice")
        await sync_world.quiet()
    deletes = [f.get("path") for f in m.frames if f.get("type") == "file_push" and f.get("action") == "delete"]
    assert deletes == []
    assert m.tree() == {"Workspace/notes.md": V1, "Workspace/.claude/notes-of-the-cli.json": OWN}
    assert sync_world.tree() == {REL: V1}

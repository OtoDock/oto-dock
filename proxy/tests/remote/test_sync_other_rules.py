"""A machine's list made by other rules than the platform's (its ``rules`` word):
drift cannot delete. A path it does not list is unknown there, and what it lists
merges as any file. Only a list that names the platform's own word reads an
absence as a delete; one that names another word, or none, was made by other
rules."""

import pytest

from core import sync_rules
from core.remote.sync.merge import FileEntry, diff_manifests
from tests.remote.sync_rig import sha

OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64
V1 = b"the first version"
GONE, KEPT = "workspace/hidden.md", "workspace/notes.md"


def _plan(*, rules_differ: bool):
    local = [FileEntry("workspace/kept.md", OLD, 1, 1.0), FileEntry("workspace/new.md", OLD, 1, 1.0),
             FileEntry("workspace/listed.md", NEW, 1, 1.0)]
    remote = [{"path": "workspace/listed.md", "hash": OLD, "size": 1, "mtime": 1.0},
              {"path": "workspace/there.md", "hash": OLD, "size": 1, "mtime": 1.0}]
    base = {"workspace/kept.md": (OLD, 1.0), "workspace/gone-here.md": (OLD, 1.0),
            "workspace/listed.md": (OLD, 1.0)}
    return diff_manifests(local, remote, base=base, clock_offset=0.0, target_role="manager",
                          target_username="alice", rules_differ=rules_differ)


@pytest.mark.parametrize("rules_differ", [True, False], ids=["other rules", "the platform's rules"])
def test_other_rules_read_an_absence_as_unknown(rules_differ):
    plan = _plan(rules_differ=rules_differ)
    ops = {a.rel_path: (a.op, a.clear_base) for a in plan.actions}
    listed = {"workspace/listed.md": ("push", False), "workspace/there.md": ("pull", False)}
    if rules_differ:
        assert ops == listed and plan.left_unread == ["workspace/new.md"]
    else:
        assert ops == {**listed, "workspace/kept.md": ("delete_platform", True),
                       "workspace/gone-here.md": ("noop", True), "workspace/new.md": ("push", False)}


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["a later word", None, sync_rules.RULES],
                         ids=["other rules", "no word", "the platform's rules"])
async def test_a_list_by_other_rules_deletes_nothing_on_either_side(sync_world, monkeypatch, word):
    """The computer's program names the rules its list was made by. A file both
    sides held, which the list does not name, stays here with its base when those
    rules are not the platform's, or when the list names none, and nothing is
    pushed to it. By the platform's own rules the same absence is a delete there."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    for rel in (GONE, KEPT):
        sync_world.in_step(m, rel, V1)
    m.remove(GONE)
    send = m.enqueue_send

    async def naming(msg):
        if msg.get("type") == "file_manifest":
            assert msg.get("rules") == sync_rules.RULES
            msg = {**msg, "rules": word} if word is not None else {
                k: v for k, v in msg.items() if k != "rules"}
        await send(msg)

    monkeypatch.setattr(m, "enqueue_send", naming)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(KEPT) == sync_world.holds(KEPT) == V1 and m.holds(GONE) is None
    if word == sync_rules.RULES:
        assert sync_world.holds(GONE) is None and sync_world.base(GONE) is None
    else:
        assert sync_world.holds(GONE) == V1 and sync_world.base(GONE) == sha(V1) and not m.pushes(GONE)

"""Releases and rollback of single-file apps.

Load-bearing: a viewer is served the copy made at pin time and never the
working file the agent edits; the pointer and the hash move together; a
rollback serves the previous copy at once; a row from before releases
existed (empty pointer) keeps serving its working file; the copies leave
with their row.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.path_policy import SecurityContext
from auth.providers import UserContext, get_current_user
from core.session import session_state
from services.apps import releases
from storage import database as task_store

client = TestClient(app)

SID = "sess-rel-alice"
SID_SHARED = "sess-rel-shared"
AGENT = "rel-agent"


def _user(sub: str = "alice-sub", role: str = "member",
          agent_roles: dict[str, str] | None = None, is_api_key: bool = False) -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role=role,
                       agents=[AGENT], is_api_key=is_api_key,
                       agent_roles={AGENT: "manager"} if agent_roles is None else agent_roles)


def _as(user: UserContext | None) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture(autouse=True)
def authed():
    _as(_user())
    from api.apps import apps as apps_api
    apps_api._fire_rate.clear()
    yield
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def agent_tree(tmp_path, monkeypatch):
    agents_root = tmp_path / "agents"
    (agents_root / AGENT / "users" / "alice" / "workspace").mkdir(parents=True)
    (agents_root / AGENT / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    task_store.upsert_user("alice-sub", "alice@test.com", "Alice", "member")
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", ("alice", "alice-sub"))
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", ("bob", "bob-sub"))
        conn.commit()
    task_store.add_user_agent("alice-sub", AGENT, "manager", "test")
    task_store.add_user_agent("bob-sub", AGENT, "viewer", "test")
    session_state.set_session_security(SID, SecurityContext(
        role="manager", username="alice", agent=AGENT, is_admin_agent=False))
    session_state.set_session_security(SID_SHARED, SecurityContext(
        role="manager", username="", agent=AGENT, is_admin_agent=False))
    yield agents_root / AGENT
    for sid in (SID, SID_SHARED):
        session_state._session_security.pop(sid, None)


def _hook(op: str, payload: dict, sid: str = SID):
    payload.setdefault("session_id", sid)
    with patch("api.hooks.pins.verify_session_match_async"):
        return client.post(f"/v1/hooks/apps/{op}", json=payload,
                           headers={"Authorization": "Bearer dummy"})


def _pin(payload: dict, sid: str = SID):
    return _hook("pin", payload, sid)


def _served(app_id: str, **params) -> str:
    r = client.get(f"/v1/apps/{app_id}/html", params=params)
    assert r.status_code == 200, r.text
    return r.text


# ───────────────────────── the release copy ─────────────────────────────────


def test_pin_cuts_a_release_and_viewers_read_it_not_the_working_file(agent_tree):
    body = _pin({"slug": "sched", "html": "<p>v1</p>"}).json()
    assert body["release"] == 1
    row = task_store.get_app(body["app_id"])
    assert row["release_path"] == f"app-releases/users/alice/{row['id']}/1/index.html"
    copy = agent_tree / row["release_path"]
    assert copy.read_text() == "<p>v1</p>"
    assert row["release_sha256"] == hashlib.sha256(b"<p>v1</p>").hexdigest()
    # No temp file lingers from the atomic write.
    assert not list((agent_tree / "users/alice/workspace/apps").glob("*.tmp"))
    # The agent edits the working file: viewers see the release until the
    # next pin; the owner may preview the edit.
    (agent_tree / row["rel_path"]).write_text("<p>edited</p>")
    assert "<p>v1</p>" in _served(row["id"])
    assert "<p>edited</p>" in _served(row["id"], preview=1)
    again = _pin({"slug": "sched"}).json()  # html-less re-pin deploys the edit
    assert again["release"] == 2
    assert "<p>edited</p>" in _served(row["id"])


def test_shared_rows_release_under_the_shared_bucket_and_preview_is_for_editors(agent_tree):
    body = _pin({"slug": "team", "html": "<p>t1</p>"}, sid=SID_SHARED).json()
    row = task_store.get_app(body["app_id"])
    assert row["release_path"] == f"app-releases/shared/{row['id']}/1/index.html"
    (agent_tree / row["rel_path"]).write_text("<p>draft</p>")
    # A viewer asking for the preview gets the release, silently.
    _as(_user("bob-sub", agent_roles={AGENT: "viewer"}))
    assert "<p>t1</p>" in _served(row["id"], preview=1)
    _as(_user())
    assert "<p>draft</p>" in _served(row["id"], preview=1)


def test_keeps_three_releases_and_rolls_back_one_at_a_time(agent_tree):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    for i in (2, 3, 4):
        assert _pin({"slug": "s", "html": f"<p>{i}</p>"}).json()["release"] == i
    row = task_store.get_app(app_id)
    assert releases.release_numbers(row) == [2, 3, 4]
    listed = client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]
    assert listed["release"] == 4 and listed["has_previous_release"] is True
    # The menu's Roll back (human) → release 3, then 2, then nothing.
    assert client.post(f"/v1/apps/{app_id}/rollback").json()["release"] == 3
    assert "<p>3</p>" in _served(app_id)
    assert _hook("rollback", {"slug": "s"}).json()["release"] == 2
    assert "<p>2</p>" in _served(app_id)
    r = client.post(f"/v1/apps/{app_id}/rollback")
    assert r.status_code == 409 and "no previous release" in r.json()["detail"]
    assert client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]["has_previous_release"] is False
    # The next pin cuts 5 from the working file (which still holds 4).
    assert _pin({"slug": "s"}).json()["release"] == 5
    assert "<p>4</p>" in _served(app_id)


def test_rollback_is_human_only_and_needs_manage_authority(agent_tree):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}, sid=SID_SHARED).json()["app_id"]
    _pin({"slug": "s", "html": "<p>2</p>"}, sid=SID_SHARED)
    _as(_user(is_api_key=True))
    assert client.post(f"/v1/apps/{app_id}/rollback").status_code == 403
    _as(_user("bob-sub", agent_roles={AGENT: "viewer"}))
    assert client.post(f"/v1/apps/{app_id}/rollback").status_code == 403
    _as(_user())
    assert client.post(f"/v1/apps/{app_id}/rollback").status_code == 200


def test_damaged_release_is_refused_and_a_missing_one_falls_back(agent_tree):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    row = task_store.get_app(app_id)
    copy = agent_tree / row["release_path"]
    copy.write_text("<p>tampered</p>")
    r = client.get(f"/v1/apps/{app_id}/html")
    assert r.status_code == 404 and "damaged" in r.text
    copy.unlink()
    # Gone from disk: the working file serves; the boot reconcile clears the
    # pointer and logs it.
    assert "<p>1</p>" in _served(app_id)
    assert releases.reconcile()["cleared"] == 1
    assert task_store.get_app(app_id)["release_path"] == ""


def test_reconcile_reaps_release_dirs_without_a_row(agent_tree):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    orphan = agent_tree / "app-releases" / "users" / "alice" / str(uuid.uuid4()) / "1"
    orphan.mkdir(parents=True)
    (orphan / "index.html").write_text("x")
    assert releases.reconcile()["reaped"] == 1
    assert not orphan.exists()
    assert (agent_tree / task_store.get_app(app_id)["release_path"]).is_file()


def test_reconcile_never_reads_a_release_it_could_not_look_at_as_missing(agent_tree, tmp_path):
    # The releases folder reached through a link below the agent's folder (a
    # stand-in in the test's own folder): the boot keeps the row's release
    # instead of clearing it.
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    release = task_store.get_app(app_id)["release_path"]
    moved = tmp_path / "moved-releases"
    (agent_tree / "app-releases").rename(moved)
    (agent_tree / "app-releases").symlink_to(moved)
    assert releases.reconcile()["cleared"] == 0
    assert task_store.get_app(app_id)["release_path"] == release


def test_rows_from_before_releases_serve_the_working_file(agent_tree):
    row = task_store.upsert_app(AGENT, "alice", "alice-sub", "old", title="Old",
                                rel_path="users/alice/workspace/apps/old.html")
    path = agent_tree / row["rel_path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("<p>old</p>")
    assert row["release_path"] == ""
    assert "<p>old</p>" in _served(row["id"])
    assert client.get(f"/v1/apps?agent={AGENT}").json()["apps"][0]["release"] == 0


def test_copies_leave_with_the_row(agent_tree, monkeypatch):
    # Hard unpin from the agent.
    app_id = _pin({"slug": "gone", "html": "<p>1</p>"}).json()["app_id"]
    row = task_store.get_app(app_id)
    assert releases.app_release_dir(row).is_dir()
    assert _hook("unpin", {"slug": "gone"}).status_code == 200
    assert not releases.app_release_dir(row).exists()
    # The hidden-row prune: with a bound of one parked row, hiding a second
    # one prunes the older and removes its copies (the store's own binding
    # drives the prune; the facade's drives the pin cap, left alone).
    monkeypatch.setattr("storage.apps.db_apps.MAX_APPS_PER_SCOPE", 1)
    first = task_store.get_app(_pin({"slug": "a", "html": "<p>a</p>"}).json()["app_id"])
    second = task_store.get_app(_pin({"slug": "b", "html": "<p>b</p>"}).json()["app_id"])
    assert client.delete(f"/v1/apps/{first['id']}").status_code == 200
    assert client.delete(f"/v1/apps/{second['id']}").status_code == 200
    assert task_store.get_app(first["id"]) is None
    assert not releases.app_release_dir(first).exists()
    assert releases.app_release_dir(second).is_dir()


def test_deploy_frame_reaches_the_audience_with_the_manifest_signature(agent_tree):
    from services.notifications import notification_manager as nm
    with patch.object(nm, "push_live", return_value=1) as pushed:
        body = _pin({"slug": "live", "html": "<p>1</p>"}).json()
    frames = [c.args[1] for c in pushed.call_args_list if c.args[1].get("type") == "app_deployed"]
    assert [(f["app_id"], f["release"]) for f in frames] == [(body["app_id"], 1)]
    assert frames[0]["actions_sig"] == task_store.manifest_sig(task_store.get_app(body["app_id"]))
    assert pushed.call_args_list[0].args[0] == "alice-sub"


# ───────────────────────── folder releases ────────────────────────


def _folder_row(slug: str = "board") -> dict:
    return task_store.upsert_app(AGENT, "alice", "alice-sub", slug, title="Board",
                                 rel_path=f"users/alice/workspace/apps/{slug}", kind="folder")


def _tree(root, files: dict[str, str]):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def test_folder_release_copies_the_tree_with_a_manifest_and_verifies_each_file(agent_tree):
    import json
    row = _folder_row()
    src = _tree(agent_tree / row["rel_path"], {
        "app.json": '{"title":"Board"}',
        "client/index.html": "<p>v1</p>",
        "client/app.js": "console.log(1)",
        "server/index.ts": "export {}",
        "data/app.db": "never copied",
        "server/node_modules/x/index.js": "never copied",
        ".env": "never copied",
    })
    rel, sha, n = releases.cut_folder_release(row, src)
    assert (rel, n) == (f"app-releases/users/alice/{row['id']}/1", 1)
    row = task_store.set_app_release(row["id"], rel, sha)
    d = agent_tree / rel
    manifest = json.loads((d / "manifest.json").read_text())
    assert sorted(manifest["files"]) == ["app.json", "client/app.js", "client/index.html",
                                         "server/index.ts"]
    assert sha == hashlib.sha256((d / "manifest.json").read_bytes()).hexdigest()
    # data/ is never copied (the release carries an EMPTY data/ as the
    # mount point of the app's real data); node_modules and dotfiles stay.
    assert (d / "data").is_dir() and not list((d / "data").iterdir())
    assert not (d / "server/node_modules").exists()
    assert not (d / ".env").exists() and not list(d.parent.glob("*.tmp"))
    # Every served file is verified; the manifest is the truth.
    assert releases.read_release(row) == b"<p>v1</p>"
    assert releases.read_release_file(d, "client/app.js") == b"console.log(1)"
    assert releases.read_release_file(d, "client/missing.js") is None
    assert releases.find_release_by_sha(row, sha) == d
    assert releases.find_release_by_sha(row, "0" * 64) is None
    (d / "client/app.js").write_text("tampered")
    with pytest.raises(releases.ReleaseDamaged):
        releases.read_release_file(d, "client/app.js")
    # An identical tree hashes the same (the client routes address a
    # release by content).
    (d / "client/app.js").write_text("console.log(1)")
    rel2, sha2, n2 = releases.cut_folder_release(row, src)
    assert (n2, sha2) == (2, sha)
    assert releases.current_number(row) == 1
    assert releases.previous_number(task_store.set_app_release(row["id"], rel2, sha2)) == 1


def test_folder_releases_keep_three_skip_the_pending_copy_and_reconcile(agent_tree):
    row = _folder_row("k")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    for i in range(1, 5):
        (src / "client/index.html").write_text(f"<p>{i}</p>")
        rel, sha, n = releases.cut_folder_release(row, src)
        row = task_store.set_app_release(row["id"], rel, sha)
        releases.prune(row)  # a folder prunes when the release goes live
    assert releases.release_numbers(row) == [2, 3, 4]
    # A pending copy (waiting for approval) is neither counted, nor pruned,
    # nor rolled back to.
    (src / "client/index.html").write_text("<p>5</p>")
    rel5, sha5, n5 = releases.cut_folder_release(row, src)
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE pinned_apps SET pending_release=%s WHERE id=%s", (n5, row["id"]))
        conn.commit()
    row = task_store.get_app(row["id"])
    assert n5 == 5 and releases.release_numbers(row) == [2, 3, 4]
    assert releases.previous_number(row) == 3
    assert (releases.app_release_dir(row) / "5" / "manifest.json").is_file()
    # point_to reads an older tree's hash; a pruned number is damage.
    assert releases.point_to(row, 3)[1] == releases.tree_sha(releases.app_release_dir(row) / "3")
    with pytest.raises(releases.ReleaseDamaged):
        releases.point_to(row, 1)
    # Reconcile: a folder row whose manifest is gone falls back to the
    # working tree; the pointer is cleared.
    (releases.app_release_dir(row) / "4" / "manifest.json").unlink()
    assert releases.reconcile()["cleared"] == 1
    assert task_store.get_app(row["id"])["release_path"] == ""


def _cut_live(row: dict, src) -> tuple[dict, int]:
    """A release cut and taken live as ``go_live`` takes it: pointed, on the
    record, pruned."""
    rel, sha, n = releases.cut_folder_release(row, src)
    before = releases.current_number(row)
    row = task_store.set_app_release(row["id"], rel, sha)
    releases.mark_served(row, n, before)
    releases.prune(row)
    return row, n


def test_a_roll_back_brings_back_only_a_release_that_served(agent_tree):
    row = _folder_row("served")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    releases.seed_served(row)
    row, one = _cut_live(row, src)
    # A deploy that stopped after its cut, before it parked or went live.
    (src / "client/index.html").write_text("<p>cut</p>")
    _rel, _sha, cut = releases.cut_folder_release(row, src)
    (src / "client/index.html").write_text("<p>3</p>")
    rel, sha, three = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    releases.mark_served(row, three)
    assert (one, cut, three) == (1, 2, 3)
    assert releases.release_numbers(row) == [1, 3]
    assert releases.previous_number(row) == 1
    releases.prune(row)
    assert not (releases.app_release_dir(row) / str(cut)).exists(), "prune removes a copy that never served"
    assert releases.previous_number(row) == 1
    # A copy that waits for approval is off the record too, and stays.
    (src / "client/index.html").write_text("<p>4</p>")
    _rel, _sha, waiting = releases.cut_folder_release(row, src)
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE pinned_apps SET pending_release=%s WHERE id=%s", (waiting, row["id"]))
        conn.commit()
    releases.prune(task_store.get_app(row["id"]))
    assert (releases.app_release_dir(row) / str(waiting)).is_dir(), "prune keeps the waiting copy"


def test_the_served_record_keeps_only_the_releases_still_on_disk(agent_tree):
    """A pruned release's number leaves the record at the next go-live, so the
    record never grows past what ``served`` reads."""
    row = _folder_row("long-life")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>0</p>"})
    releases.seed_served(row)
    for i in range(1, 6):
        (src / "client/index.html").write_text(f"<p>{i}</p>")
        row, _n = _cut_live(row, src)
    releases.prune(row)
    on_disk = set(releases._all_numbers(row))
    assert on_disk < {1, 2, 3, 4, 5}
    (src / "client/index.html").write_text("<p>6</p>")
    row, six = _cut_live(row, src)
    assert releases.served(row) == on_disk | {six}


def test_a_2_0_release_history_rolls_back_as_before_and_is_seeded_before_the_first_cut(agent_tree):
    row = _folder_row("legacy")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    for i in (1, 2):
        (src / "client/index.html").write_text(f"<p>{i}</p>")
        rel, sha, _n = releases.cut_folder_release(row, src)
        row = task_store.set_app_release(row["id"], rel, sha)
    # A release of 2.0 that waits for approval is no release that served.
    (src / "client/index.html").write_text("<p>3</p>")
    _rel, _sha, waiting = releases.cut_folder_release(row, src)
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE pinned_apps SET pending_release=%s WHERE id=%s", (waiting, row["id"]))
        conn.commit()
    row = task_store.get_app(row["id"])
    assert releases.served(row) is None
    assert releases.release_numbers(row) == [1, 2] and releases.previous_number(row) == 1
    releases.seed_served(row)
    assert releases.served(row) == {1, 2}
    # This deploy's cut is never taken in by the seed.
    (src / "client/index.html").write_text("<p>cut</p>")
    releases.cut_folder_release(row, src)
    releases.seed_served(row)
    assert releases.served(row) == {1, 2} and releases.release_numbers(row) == [1, 2]


def test_the_live_release_counts_even_off_its_record(agent_tree):
    row = _folder_row("stopped")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    releases.seed_served(row)
    row, _one = _cut_live(row, src)
    # Pointed at its new release, stopped before the record was written.
    (src / "client/index.html").write_text("<p>2</p>")
    rel, sha, two = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    assert two not in releases.served(row)
    assert releases.release_numbers(row) == [1, 2] and releases.previous_number(row) == 1
    releases.prune(row)
    assert (releases.app_release_dir(row) / str(two)).is_dir(), "prune keeps the live copy off its record"


def test_a_release_that_went_live_off_its_record_stays_at_the_next_go_live(agent_tree):
    """A stop between the row's pointing and the record's write leaves a
    live release off the record: the next go-live records it beside the new
    one, so a roll back reaches it and ``prune`` keeps its copy."""
    row = _folder_row("offrecord")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    releases.seed_served(row)
    row, _one = _cut_live(row, src)
    (src / "client/index.html").write_text("<p>2</p>")
    row, _two = _cut_live(row, src)
    (src / "client/index.html").write_text("<p>3</p>")
    rel, sha, three = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)          # pointed, the record not written
    (src / "client/index.html").write_text("<p>4</p>")
    row, four = _cut_live(row, src)
    assert {three, four} <= releases.served(row)
    assert releases.previous_number(row) == three
    assert (releases.app_release_dir(row) / str(three)).is_dir()


def test_an_empty_roll_back_record_is_damage_and_an_empty_served_record_stays(agent_tree):
    """The two records share one reader and keep each its own rule: an empty
    ``rolled-back`` file is damage, and an empty ``served`` record (a new app,
    seeded before its first cut) stays, so a copy a killed deploy left is not
    counted and ``prune`` removes it."""
    row = _folder_row("empties")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    releases.seed_served(row)
    assert releases.served(row) == frozenset()
    assert (releases.app_release_dir(row) / releases.SERVED_NAME).is_file()
    _rel, _sha, cut = releases.cut_folder_release(row, src)       # a deploy killed after its cut
    releases.prune(row)
    assert not (releases.app_release_dir(row) / str(cut)).exists()
    (releases.app_release_dir(row) / releases.ROLLED_BACK_NAME).write_text("")
    with pytest.raises(releases.ReleaseDamaged):
        releases.rolled_back(row)


def test_a_damaged_record_answers_each_reader_and_a_release_still_goes_live(agent_tree):
    row = _folder_row("damaged")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    releases.seed_served(row)
    row, _one = _cut_live(row, src)
    (src / "client/index.html").write_text("<p>2</p>")
    row, two = _cut_live(row, src)
    (releases.app_release_dir(row) / releases.SERVED_NAME).write_text("not numbers")
    assert releases.release_numbers(row) == [two] and releases.previous_number(row) is None
    releases.prune(row)
    assert (releases.app_release_dir(row) / "1").is_dir(), "prune removes nothing it cannot judge"
    # The record is written again with the release that served until now
    # beside the new one, so the copy a person may roll back to stays.
    (src / "client/index.html").write_text("<p>3</p>")
    row, three = _cut_live(row, src)
    assert releases.served(row) == {two, three}
    assert releases.previous_number(row) == two and (releases.app_release_dir(row) / str(two)).is_dir()


def test_a_file_app_keeps_its_roll_back_rule(agent_tree):
    row = task_store.upsert_app(AGENT, "alice", "alice-sub", "page", title="Page",
                                rel_path="users/alice/workspace/apps/page.html")
    releases.seed_served(row)
    releases.mark_served(row, 1)
    assert not (releases.app_release_dir(row) / releases.SERVED_NAME).exists()


def test_folder_release_refuses_symlinks_and_caps(agent_tree, monkeypatch):
    row = _folder_row("caps")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>"})
    (src / "client" / "link.js").symlink_to("/etc/hostname")
    with pytest.raises(releases.ReleaseInvalid):
        releases.cut_folder_release(row, src)
    (src / "client" / "link.js").unlink()
    monkeypatch.setattr(releases, "MAX_RELEASE_FILES", 2)
    (src / "client" / "extra.js").write_text("x")
    with pytest.raises(releases.ReleaseInvalid):
        releases.cut_folder_release(row, src)
    (src / "client" / "extra.js").unlink()
    monkeypatch.setattr(releases, "MAX_RELEASE_FILE_BYTES", 4)
    with pytest.raises(releases.ReleaseInvalid):
        releases.cut_folder_release(row, src)
    # Nothing was copied for a refused tree.
    assert not releases.app_release_dir(row).exists()
    # The database lives outside the workspace, keyed by slug: never synced,
    # never listed by the files API, metered by the quota bucket.
    from core.remote import file_sync
    from services.infra import storage_quota
    assert releases.app_data_dir(row) == agent_tree / "app-data" / "users" / "alice" / "caps"
    assert releases.log_path(row) == releases.app_release_dir(row) / "app.log"
    assert file_sync.is_platform_only_tree("app-data/users/alice/caps/app.db")
    assert file_sync.should_sync_to_target("app-data/users/alice/caps/app.db", "alice", "manager") is False
    assert releases.data_root(agent_tree, "alice") in storage_quota.user_scope_dirs(AGENT, "alice")


# ───────────────────────── nothing outside the tree (safe_fs) ───────────────


def test_write_atomic_never_writes_through_a_link(agent_tree, tmp_path):
    """The app writers (a pin's working file, ``files.write``) replace the
    name inside the agent's tree and never write through a link: not one
    planted at the old fixed temporary name, not one in place of a parent."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_text("untouched")
    apps = agent_tree / "workspace" / "apps"
    apps.mkdir(parents=True)
    target = apps / "x.html"
    (apps / "x.html.tmp").symlink_to(victim)
    releases.write_atomic(target, "<p>new</p>")
    assert target.read_text() == "<p>new</p>" and victim.read_text() == "untouched"
    (agent_tree / "workspace" / "apps2").symlink_to(outside)
    with pytest.raises(OSError):
        releases.write_atomic(agent_tree / "workspace" / "apps2" / "y.html", "<p>no</p>")
    assert sorted(p.name for p in outside.iterdir()) == ["victim.txt"]


def test_a_file_apps_release_is_never_cut_from_a_link(agent_tree, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET-CONTENT")
    row = task_store.upsert_app(AGENT, "alice", "alice-sub", "linked", title="Linked",
                                rel_path="users/alice/workspace/apps/linked.html")
    working = agent_tree / row["rel_path"]
    working.parent.mkdir(parents=True, exist_ok=True)
    working.symlink_to(secret)
    with pytest.raises(releases.ReleaseInvalid):
        releases.cut_release(row, working)
    assert not releases.app_release_dir(row).exists()


def test_an_oversize_single_file_app_is_refused_by_its_size(agent_tree):
    row = task_store.upsert_app(AGENT, "alice", "alice-sub", "big", title="Big",
                                rel_path="users/alice/workspace/apps/big.html")
    working = agent_tree / row["rel_path"]
    working.parent.mkdir(parents=True, exist_ok=True)
    working.write_bytes(b"<p>" + b"x" * (9 * 1024 * 1024) + b"</p>")
    with pytest.raises(releases.ReleaseInvalid) as e:
        releases.cut_release(row, working)
    assert e.value.reason == "big.html is larger than 8 MB"
    assert not releases.app_release_dir(row).exists()


def test_the_walk_keeps_its_answers_and_refuses_a_linked_root(agent_tree, tmp_path):
    outside = tmp_path / "elsewhere"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "x.js").write_text("x")
    (outside / "f.js").write_text("f")
    src = _tree(agent_tree / "workspace" / "apps" / "walk", {
        "app.json": "{}", "client/index.html": "<p>1</p>", ".hidden": "no"})
    (src / "client" / "linked-dir").symlink_to(outside / "sub")      # skipped, as os.walk did
    (src / ".dot-link").symlink_to(outside / "f.js")                 # a dot name: skipped
    assert [rel for rel, _p in releases.walk_tree(src)] == ["app.json", "client/index.html"]
    (src / "client" / "file-link.js").symlink_to(outside / "f.js")   # refused
    with pytest.raises(releases.ReleaseInvalid):
        releases.walk_tree(src)
    (src / "client" / "file-link.js").unlink()
    assert releases.walk_tree(agent_tree / "workspace" / "apps" / "missing") == []
    (agent_tree / "workspace" / "apps" / "via-link").symlink_to(outside)
    with pytest.raises(releases.ReleaseInvalid):
        releases.walk_tree(agent_tree / "workspace" / "apps" / "via-link")


def test_a_release_is_copied_from_the_tree_without_following_a_swap(agent_tree, tmp_path, monkeypatch):
    """The swap-after-check class on the apps side: the walk judged the tree, then a
    file turned into a link before the copy; the copy refuses it and nothing
    from outside lands in a release, the preview slot or a render's copy."""
    import asyncio

    from services.apps import app_deploy, app_render
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET-CONTENT")
    row = _folder_row("swap")
    src = _tree(agent_tree / row["rel_path"], {"app.json": "{}", "client/index.html": "<p>1</p>",
                                                "client/app.js": "console.log(1)"})
    real_walk = releases.walk_tree

    def swapping(source):
        files = real_walk(source)
        target = source / "client" / "app.js"
        if not target.is_symlink():
            target.unlink()
            target.symlink_to(secret)
        return files

    def reset() -> None:
        target = src / "client" / "app.js"
        target.unlink()
        target.write_text("console.log(1)")

    monkeypatch.setattr(releases, "walk_tree", swapping)
    with pytest.raises(releases.ReleaseInvalid):
        releases.cut_folder_release(row, src)
    reset()
    with pytest.raises((releases.ReleaseInvalid, app_deploy.DeployError)):
        asyncio.run(app_deploy.cut_preview(row, src))
    reset()
    with pytest.raises(releases.ReleaseInvalid):
        app_render.copy_working_tree(row, src)
    base = releases.app_release_dir(row)
    for p in base.rglob("*") if base.exists() else []:
        assert not p.is_file() or "SECRET-CONTENT" not in p.read_text(errors="replace"), p


def test_a_file_named_data_at_the_root_is_a_refusal_not_a_server_error(agent_tree):
    src = agent_tree / "workspace" / "apps" / "datafile"
    src.mkdir(parents=True)
    (src / "app.json").write_text('{"title": "T"}')
    (src / "index.html").write_text("<p>x</p>")
    (src / "data").write_text("not a folder")
    dest = agent_tree / "app-releases" / "shared" / "x" / "1"
    with pytest.raises(releases.ReleaseInvalid, match="reserved"):
        releases.copy_tree(src, dest)


# An agent's folder may itself be a link the install's operator made
# (core/agent_folder.py): what was deployed before is served, rolled back and
# cleaned up through that one link, as on 1.9.1. A new release still opens
# from the agents folder, and stays refused there as on 1.9.1.


def _link_the_agents_folder(agent_tree, tmp_path):
    real = tmp_path / "disk2" / AGENT
    real.parent.mkdir()
    agent_tree.rename(real)
    agent_tree.symlink_to(real)
    return real


def test_a_linked_agents_app_is_served_rolled_back_and_removed(agent_tree, tmp_path):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    assert _pin({"slug": "s", "html": "<p>2</p>"}).json()["release"] == 2
    real = _link_the_agents_folder(agent_tree, tmp_path)
    assert "<p>2</p>" in _served(app_id)
    assert releases.release_numbers(task_store.get_app(app_id)) == [1, 2]
    assert client.post(f"/v1/apps/{app_id}/rollback").json()["release"] == 1
    assert "<p>1</p>" in _served(app_id)
    row = task_store.get_app(app_id)
    assert _hook("unpin", {"slug": "s"}).status_code == 200
    assert not (real / releases.app_release_dir(row).relative_to(agent_tree)).exists()


def test_a_linked_agents_old_copies_are_pruned_and_swept(agent_tree, tmp_path):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    for i in (2, 3, 4):
        _pin({"slug": "s", "html": f"<p>{i}</p>"})
    row = task_store.get_app(app_id)
    base = releases.app_release_dir(row)
    (base / "1").mkdir()
    (base / "1" / "index.html").write_text("<p>1</p>")
    stale = base / f"{releases.SCRATCH_DATA_PREFIX}old"
    stale.mkdir()
    os.utime(stale, (0, 0))
    from services.apps import app_deploy
    snaps = [f"rollback-2026010{i}T000000.sqlite" for i in range(1, app_deploy.KEEP_ROLLBACK_SNAPSHOTS + 3)]
    for name in snaps:
        (base / name).write_text("old")
    _link_the_agents_folder(agent_tree, tmp_path)
    releases.prune(row)
    assert releases.release_numbers(row) == [2, 3, 4]
    releases.sweep_stale(base, releases.SCRATCH_DATA_PREFIX, 60)
    assert not stale.exists()
    app_deploy._prune_rollback_snapshots(row)
    assert sorted(p.name for p in base.glob("rollback-*")) == snaps[-app_deploy.KEEP_ROLLBACK_SNAPSHOTS:]
    assert releases.drop_db_copies(row) == app_deploy.KEEP_ROLLBACK_SNAPSHOTS
    assert not list(base.glob("rollback-*"))


def test_the_boot_reconcile_looks_through_a_linked_agents_folder(agent_tree, tmp_path):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    release = task_store.get_app(app_id)["release_path"]
    orphan = agent_tree / "app-releases" / "users" / "alice" / str(uuid.uuid4()) / "1"
    orphan.mkdir(parents=True)
    _link_the_agents_folder(agent_tree, tmp_path)
    assert releases.reconcile() == {"cleared": 0, "reaped": 1}
    assert task_store.get_app(app_id)["release_path"] == release
    assert not orphan.exists()


def test_a_new_release_on_a_linked_agents_folder_stays_refused(agent_tree, tmp_path):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    real = _link_the_agents_folder(agent_tree, tmp_path)
    row = task_store.get_app(app_id)
    with pytest.raises(OSError):
        releases.write_atomic(agent_tree / row["rel_path"], "<p>2</p>")
    with pytest.raises(releases.ReleaseInvalid):
        releases.cut_release(row, agent_tree / row["rel_path"])
    assert releases.release_numbers(task_store.get_app(app_id)) == [1]
    assert "<p>1</p>" in _served(app_id)
    assert not list(real.glob("app-releases/users/alice/*/2"))


def test_a_link_below_a_linked_agents_folder_serves_and_removes_nothing(agent_tree, tmp_path):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    real = _link_the_agents_folder(agent_tree, tmp_path)
    moved = tmp_path / "moved-releases"
    (real / "app-releases").rename(moved)
    (real / "app-releases").symlink_to(moved)
    row = task_store.get_app(app_id)
    assert releases.read_release(row) is None
    assert releases.release_numbers(row) == []
    releases.remove_release_dir(row)
    assert releases.reconcile()["cleared"] == 0
    assert list(moved.glob("users/alice/*/1/index.html"))


def test_the_boot_reconcile_keeps_the_releases_of_an_agent_whose_folder_is_away(agent_tree, tmp_path, caplog):
    app_id = _pin({"slug": "s", "html": "<p>1</p>"}).json()["app_id"]
    release = task_store.get_app(app_id)["release_path"]
    real = _link_the_agents_folder(agent_tree, tmp_path)
    real.rename(real.with_name(AGENT + ".away"))
    with caplog.at_level("WARNING"):
        assert releases.reconcile()["cleared"] == 0
    assert task_store.get_app(app_id)["release_path"] == release
    assert any("App release not looked at, kept" in r.getMessage() for r in caplog.records)


# ──────────── a release from a session built below its person's role ───────


def _below_its_persons_role(below: bool = True) -> None:
    session_state.set_session_security(SID, SecurityContext(
        role="manager", role_cap="manager" if below else "", username="alice", agent=AGENT,
        is_admin_agent=False))


def test_a_page_pinned_below_its_persons_role_waits_for_a_person_as_a_deploy(agent_tree):
    """Its page runs the app's approved actions for whoever opens it: the
    release waits on the card and the session reads the deploy's words,
    while viewers keep the live page. The approval takes it live. A pin at
    the person's own role goes live at once and the page that waited gives
    way to it."""
    import sys

    from services.apps import release_hold
    from tests._paths import CUSTOM_MCPS
    if str(CUSTOM_MCPS / "display-mcp") not in sys.path:
        sys.path.insert(0, str(CUSTOM_MCPS / "display-mcp"))
    import app_tools
    app_id = _pin({"slug": "board", "html": "<p>one</p>"}).json()["app_id"]
    _below_its_persons_role()
    assert release_hold.waits_for_a_person(SID)
    body = _pin({"slug": "board", "html": "<p>from the call</p>"}).json()
    assert body["status"] == "pending approval" and body["below_role"] is True, body
    row = task_store.get_app(app_id)
    assert releases.current_number(row) == 1 and row["pending_release"] == body["release"] == 2
    assert "<p>one</p>" in _served(app_id)
    said = app_tools._deploy_reply("board", body, "pin_app again")[0].text
    assert "WAITING FOR APPROVAL because this session runs below its person's role" in said
    assert "Viewers keep release 1 meanwhile." in said
    r = client.post(f"/v1/apps/{app_id}/deploy/approve")
    assert r.status_code == 200, r.text
    row = task_store.get_app(app_id)
    assert releases.current_number(row) == 2 and not row["pending_release"]
    assert "<p>from the call</p>" in _served(app_id)
    assert _pin({"slug": "board", "html": "<p>again</p>"}).json()["status"] == "pending approval"
    _below_its_persons_role(False)
    body = _pin({"slug": "board", "html": "<p>own</p>"}).json()
    row = task_store.get_app(app_id)
    assert body["status"] == "ok" and releases.current_number(row) == body["release"]
    assert not row["pending_release"] and row["deploy_state"] == "idle"
    assert "<p>own</p>" in _served(app_id)


def test_a_rollback_below_its_persons_role_is_a_persons_to_make(agent_tree):
    """It would make another release live: the session is told to have its
    person roll back from the app's menu, and nothing moves. At the
    person's own role the rollback goes on as before."""
    from services.apps import release_hold
    app_id = _pin({"slug": "roll", "html": "<p>1</p>"}).json()["app_id"]
    _pin({"slug": "roll", "html": "<p>2</p>"})
    _below_its_persons_role()
    r = _hook("rollback", {"slug": "roll"})
    assert r.status_code == 409
    assert r.json()["detail"] == release_hold.ROLLBACK_WAITS.format(slug="roll", app_id=app_id)
    assert releases.current_number(task_store.get_app(app_id)) == 2
    _below_its_persons_role(False)
    assert _hook("rollback", {"slug": "roll"}).json()["release"] == 1


def test_a_new_apps_first_page_pinned_below_its_persons_role_shows_the_waiting_card(agent_tree):
    """A new app has no live page to keep: a viewer reads the card's words
    until the approval, as for a folder app's first release, and the one who
    approves previews the page. The approval takes it live."""
    from api.apps.apps import FIRST_RELEASE_WAITS
    session_state.set_session_security(SID_SHARED, SecurityContext(
        role="manager", role_cap="manager", username="", agent=AGENT, is_admin_agent=False))
    body = _pin({"slug": "first", "html": "<p>from the call</p>"}, sid=SID_SHARED).json()
    assert body["status"] == "pending approval" and body["below_role"] is True, body
    app_id = body["app_id"]
    assert not task_store.get_app(app_id)["release_path"]
    _as(_user("bob-sub", agent_roles={AGENT: "viewer"}))
    for params in ({}, {"preview": 1}):
        r = client.get(f"/v1/apps/{app_id}/html", params=params)
        assert r.status_code == 404 and FIRST_RELEASE_WAITS in r.text and "from the call" not in r.text
    _as(_user())
    assert "<p>from the call</p>" in _served(app_id, preview=1)
    assert client.get(f"/v1/apps/{app_id}/html").status_code == 404
    assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
    _as(_user("bob-sub", agent_roles={AGENT: "viewer"}))
    assert "<p>from the call</p>" in _served(app_id)


def test_the_one_who_approves_a_page_that_waits_sees_the_page_that_goes_live(agent_tree, monkeypatch):
    """The working file stays an ordinary file after the pin: the approver's
    preview reads the copy that waits, which is what the approval takes live.
    The people who approve are told once while a page waits."""
    from services.apps import app_deploy
    told: list[int] = []

    async def _notify(row, n, *a, **kw):
        told.append(n)
    monkeypatch.setattr(app_deploy, "_notify_pending", _notify)
    app_id = _pin({"slug": "page", "html": "<p>one</p>"}).json()["app_id"]
    _below_its_persons_role()
    assert _pin({"slug": "page", "html": "<p>from the call</p>"}).json()["status"] == "pending approval"
    assert _pin({"slug": "page", "html": "<p>from the call, again</p>"}).json()["status"] == "pending approval"
    assert told == [2]
    row = task_store.get_app(app_id)
    (agent_tree / row["rel_path"]).write_text("<p>changed after the pin</p>")
    previewed = _served(app_id, preview=1)
    assert "<p>from the call, again</p>" in previewed and "changed after the pin" not in previewed
    assert "<p>one</p>" in _served(app_id)
    assert client.post(f"/v1/apps/{app_id}/deploy/approve").status_code == 200
    assert "<p>from the call, again</p>" in _served(app_id)


@pytest.mark.parametrize("live, new, expect", [
    ({"server/a.ts": "1", "client/x": "1"}, {"server/a.ts": "1", "client/x": "2"}, []),
    ({"server/a.ts": "1"}, {"server/a.ts": "2"}, ["server/a.ts"]),
    ({"server/a.ts": "1"}, {"server/a.ts": "1", "server/b.ts": "1"}, ["server/b.ts"]),
    ({"server/a.ts": "1", "server/b.ts": "1"}, {"server/a.ts": "1"}, ["server/b.ts"]),
    (None, {"server/a.ts": "1", "lib/run.ts": "1", "client/x": "1"}, ["lib/run.ts", "server/a.ts"]),
    ({"server/a.ts": "1", "lib/run.ts": "1"}, {"server/a.ts": "1", "lib/run.ts": "2"}, ["lib/run.ts"]),
    ({"server/a.ts": "1"}, {"server/a.ts": "1", "bunfig.toml": "1"}, ["bunfig.toml"]),
    ({"server/a.ts": "1", "app.json": "1"}, {"server/a.ts": "1", "app.json": "2"}, []),
    ({"server/a.ts": "1", "manifest.json": "1"}, {"server/a.ts": "1", "manifest.json": "2"}, []),
])
def test_the_program_s_changes_are_its_files_that_differ_from_the_live_release(
        monkeypatch, live, new, expect):
    """``releases.server_changes``: added, changed and removed files of the
    app's program (every file outside ``client/``, ``app.json`` and the
    platform's own files aside) against the live release; a live list that
    cannot be read counts as wholly changed."""
    from pathlib import Path

    from services.apps import app_sandbox, releases as rel
    live_dir, new_dir = Path("/live"), Path("/new")
    docs = {live_dir: None if live is None else {"files": {k: {"sha256": v} for k, v in live.items()}},
            new_dir: {"files": {k: {"sha256": v} for k, v in new.items()}}}
    monkeypatch.setattr(rel, "live_release_dir", lambda row: live_dir)
    monkeypatch.setattr(rel, "read_manifest", lambda d: docs[d])
    monkeypatch.setattr(rel, "holds_secrets", lambda d: True)
    monkeypatch.setattr(app_sandbox, "server_entry", lambda d: "server/a.ts")
    assert rel.server_changes({}, new_dir) == expect


def test_a_live_release_that_declared_no_secret_counts_the_whole_program_as_changed(monkeypatch):
    """A key never comes to a program no person was shown with one: the live
    release's own declaration, read from the live copy, is asked."""
    from pathlib import Path

    from services.apps import app_sandbox, releases as rel
    files = {"files": {"server/a.ts": {"sha256": "1"}, "lib/run.ts": {"sha256": "1"},
                       "client/x": {"sha256": "1"}, "app.json": {"sha256": "1"}}}
    monkeypatch.setattr(rel, "live_release_dir", lambda row: Path("/live"))
    monkeypatch.setattr(rel, "read_manifest", lambda d: files)
    monkeypatch.setattr(app_sandbox, "server_entry", lambda d: "server/a.ts")
    asked: list = []
    monkeypatch.setattr(rel, "holds_secrets", lambda d: (asked.append(d), d != Path("/live"))[1])
    assert rel.server_changes({}, Path("/new")) == ["lib/run.ts", "server/a.ts"]
    assert Path("/live") in asked


def test_a_release_takes_no_root_file_of_a_platform_name_from_the_folder(agent_tree):
    """A folder's own root ``manifest.json`` and ``db-before.sqlite`` stay in
    the folder: the list names neither, the copy holds only what the
    platform wrote, and a second cut that changes only those two is the
    same release."""
    row = _folder_row("platformnames")
    src = _tree(agent_tree / row["rel_path"], {
        "app.json": "{}", "client/index.html": "<p>1</p>", "manifest.json": '{"files": {}}',
        "db-before.sqlite": "the folder's own", "lib/manifest.json": "{}"})
    _rel, _sha, one = releases.cut_folder_release(row, src)
    copy = releases.app_release_dir(row) / str(one)
    files = releases.read_manifest(copy)["files"]
    # Only the root's: a file of a platform name below it is the app's own.
    assert set(files) == {"app.json", "client/index.html", "lib/manifest.json"}
    assert not (copy / releases.DB_BEFORE_NAME).exists()
    (src / "manifest.json").write_text('{"files": {"other": {}}}')
    (src / "db-before.sqlite").write_text("changed")
    _rel, _sha, two = releases.cut_folder_release(row, src)
    assert releases.read_manifest(releases.app_release_dir(row) / str(two))["files"] == files


def test_a_release_cut_twice_from_one_folder_changes_no_program_file(agent_tree):
    """What the platform writes into a release itself (its file list, the
    database copy) is never the app's program."""
    import json as _json
    row = _folder_row("twice")
    src = _tree(agent_tree / row["rel_path"], {
        "app.json": _json.dumps({"title": "Twice", "secrets": [{"name": "PAY_KEY"}]}),
        "client/index.html": "<p>1</p>", "server/index.ts": "Bun.serve({});", "lib/run.ts": "export {};"})
    rel, sha, one = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    (releases.app_release_dir(row) / str(one) / releases.DB_BEFORE_NAME).write_bytes(b"rows")
    _rel, _sha, two = releases.cut_folder_release(row, src)
    assert releases.server_changes(row, releases.app_release_dir(row) / str(two)) == []
    assert all(not releases.is_program_file(name) for name in releases.PLATFORM_FILES)


def test_a_live_release_without_a_server_leaves_the_server_to_adds_server(monkeypatch):
    from pathlib import Path

    from services.apps import app_sandbox, releases as rel
    monkeypatch.setattr(rel, "live_release_dir", lambda row: Path("/live"))
    monkeypatch.setattr(app_sandbox, "server_entry", lambda d: "")
    assert rel.server_changes({}, Path("/new")) == []
    monkeypatch.setattr(rel, "live_release_dir", lambda row: None)
    assert rel.server_changes({}, Path("/new")) == []


def test_a_tree_that_runs_no_server_changes_no_server(monkeypatch):
    """A release that drops the server hands no key to code: nothing waits."""
    from pathlib import Path

    from services.apps import app_sandbox, releases as rel
    monkeypatch.setattr(rel, "live_release_dir", lambda row: Path("/live"))
    monkeypatch.setattr(app_sandbox, "server_entry", lambda d: "server/a.ts" if d == Path("/live") else "")
    monkeypatch.setattr(rel, "read_manifest", lambda d: {"files": {"server/a.ts": {"sha256": str(d)}}})
    assert rel.server_changes({}, Path("/new")) == []


@pytest.mark.parametrize("app_json, adds, changed, expect", [
    ({"secrets": [{"name": "PAY_KEY"}]}, False, ["server/a.ts"], True),
    ({"secrets": [{"name": "PAY_KEY"}]}, False, [], False),
    ({"title": "no secrets"}, False, ["server/a.ts"], False),
    ({"title": "no secrets"}, True, [], True),
    (None, False, ["server/a.ts"], False),
])
def test_code_waits_for_a_person_for_a_new_server_or_a_changed_one_with_secrets(
        tmp_path, monkeypatch, app_json, adds, changed, expect):
    """``releases.held_for_a_person``: a new server, or a changed server of
    an app whose app.json declares a secret (the live copy declares the
    same); an unreadable app.json holds none."""
    import json as _json

    from services.apps import releases as rel
    live, tree = tmp_path / "live", tmp_path / "tree"
    for d in (live, tree):
        (d / "server").mkdir(parents=True)
        (d / "server" / "index.ts").write_text("Bun.serve({});")
    (live / "app.json").write_text(_json.dumps({"secrets": [{"name": "PAY_KEY"}]}))
    if app_json is not None:
        (tree / "app.json").write_text(_json.dumps(app_json))
    monkeypatch.setattr(rel, "live_release_dir", lambda row: live)
    monkeypatch.setattr(rel, "adds_server", lambda row, d, live_serves=None: adds)
    monkeypatch.setattr(rel, "server_changes", lambda row, d: changed)
    assert rel.held_for_a_person({}, tree) is expect
    assert rel.holds_secrets(tree) is bool(app_json and app_json.get("secrets"))

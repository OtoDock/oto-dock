"""The rendered check (services/apps/app_render.py):
the verdict matrix, the pictures kept beside the releases, the
render token and the check instance living exactly as long as the job, the
fallback when no renderer answers, and the deploy that refuses a page
which fails when loaded while it keeps one that merely warns.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest

import config
from auth import render_principal as rp
from services.apps import app_deploy, app_render, app_supervisor, releases
from storage import database as task_store

AGENT = "render-job-agent"
JPEG = base64.b64encode(b"\xff\xd8\xff\xe0 fake jpeg").decode()


def _raw(**over) -> dict:
    base = {"ready": True, "frame": True, "banner": "", "console": [], "errors": [],
            "failed_requests": [], "responses": [], "csp": [], "ms": 900,
            "pages": [{"width": w, "theme": "light", "jpeg_b64": JPEG, "bytes": 22} for w in (390, 820, 1280)]
                     + [{"width": 1280, "theme": "dark", "jpeg_b64": JPEG, "bytes": 22}]}
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _tree(tmp_path, monkeypatch):
    agents_root = tmp_path / "agents"
    (agents_root / AGENT / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_root)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents_root.resolve())
    rp._live.clear()
    app_render._probe.update({"at": 0.0, "ok": False, "reason": "", "base": ""})
    yield agents_root / AGENT
    rp._live.clear()
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()


@pytest.fixture
def renderer(monkeypatch):
    """A renderer that answers what the test puts in ``answers``; records
    the token it was called with."""
    calls: list[dict] = []
    answers: list[dict] = []

    async def available():
        return True, ""

    async def call(base, token, path, *, timeout_s):
        calls.append({"token": token, "path": path, "live": rp.verify(token) is not None})
        return answers.pop(0) if answers else _raw()
    monkeypatch.setattr(app_render, "renderer_available", available)
    monkeypatch.setattr(app_render, "_call_renderer", call)
    return {"calls": calls, "answers": answers}


def _static_app(agent_dir: Path, slug: str = "board", html: str = "<p>hi</p>") -> tuple[dict, Path]:
    src = agent_dir / "workspace" / "apps" / slug
    (src / "client").mkdir(parents=True)
    (src / "app.json").write_text(json.dumps({"title": slug.title()}))
    (src / "client" / "index.html").write_text(html)
    row = task_store.upsert_app(AGENT, "", None, slug, title=slug.title(),
                                rel_path=f"workspace/apps/{slug}", kind="folder")
    return row, src


def test_a_clean_render_keeps_its_pictures_and_frees_everything(renderer, _tree):
    row, src = _static_app(_tree)
    report = asyncio.run(app_render.render_working_tree(row, src, approved=True))
    assert report.status == "ok", report
    assert [im["name"] for im in report.images] == ["phone", "tablet", "desktop", "desktop-dark"]
    checks = releases.app_release_dir(row) / app_render.CHECKS_DIRNAME
    assert (checks / "phone.jpg").read_bytes().startswith(b"\xff\xd8")
    assert json.loads((checks / "report.json").read_text())["status"] == "ok"
    assert "jpeg_b64" not in json.loads((checks / "report.json").read_text())["images"][0]
    # The renderer was called with a live token naming the scratch copy.
    call = renderer["calls"][0]
    assert call["live"] is True and call["path"].startswith(f"/apps/{row['id']}?render=")
    # Everything the job held is gone: the token, the check instance, the copy.
    assert rp._live == {}
    assert app_supervisor.get(row["id"], "check") is None
    assert not list(releases.app_release_dir(row).glob("check-*"))
    assert "Rendered clean" in report.summary()


def test_an_ask_past_the_bound_is_refused_and_a_deploy_s_check_never(renderer, _tree, monkeypatch):
    """At most ``RENDER_ASKS_MAX`` asks of an agent wait for the one
    renderer; the next is refused with its sentence, and the count comes
    back down. A deploy's own check (``render_tree``) is no ask."""
    one, src_one = _static_app(_tree, "one")
    monkeypatch.setattr(app_render, "_call_renderer", lambda *a, **k: _async(_raw()))
    monkeypatch.setattr(app_render, "_renderer_slot", asyncio.Lock(), raising=False)
    monkeypatch.setattr(app_render, "_asks", app_render.RENDER_ASKS_MAX)
    with pytest.raises(app_render.RenderBusy, match="The renderer is busy. Ask again in a minute."):
        asyncio.run(app_render.render_working_tree(one, src_one, approved=True))
    with pytest.raises(app_render.RenderBusy):
        asyncio.run(app_render.render_live(one, approved=True))
    assert app_render._asks == app_render.RENDER_ASKS_MAX
    # A deploy's check is never counted: it is never refused.
    report = asyncio.run(app_render.render_tree(one, src_one, approved=True, seed=False))
    assert report.reason != app_render.RENDER_BUSY
    monkeypatch.setattr(app_render, "_asks", 0)
    asyncio.run(app_render.render_working_tree(one, src_one, approved=True))
    assert app_render._asks == 0


async def _async(value):
    return value


def test_two_renders_at_once_queue_for_the_one_renderer(renderer, _tree, monkeypatch):
    """file-tools renders one page at a time (a second call is a 503 that
    would read as "no renderer" and skip the check): two jobs at once wait
    their turn instead of overlapping."""
    one, src_one = _static_app(_tree, "one")
    two, src_two = _static_app(_tree, "two")
    busy = {"now": 0, "max": 0}

    async def call(base, token, path, *, timeout_s):
        busy["now"] += 1
        busy["max"] = max(busy["max"], busy["now"])
        await asyncio.sleep(0.2)
        busy["now"] -= 1
        return _raw()

    monkeypatch.setattr(app_render, "_call_renderer", call)
    # A lock of this test's own: contention binds one to its loop.
    monkeypatch.setattr(app_render, "_renderer_slot", asyncio.Lock(), raising=False)

    async def both():
        return await asyncio.gather(app_render.render_working_tree(one, src_one, approved=True),
                                    app_render.render_working_tree(two, src_two, approved=True))

    reports = asyncio.run(both())
    assert [r.status for r in reports] == ["ok", "ok"] and busy["max"] == 1


def test_a_picture_the_render_browser_left_out_is_named_and_not_kept(renderer, _tree):
    """A page whose picture passed 2 MB comes back with ``omitted``: the
    verdict names it in a line, and no empty picture is attached or kept."""
    row, src = _static_app(_tree)
    pages = _raw()["pages"]
    pages[0] = {"width": 390, "theme": "light", "omitted": "the picture is larger than 2 MB"}
    renderer["answers"].append(_raw(pages=pages))
    report = asyncio.run(app_render.render_working_tree(row, src, approved=True))
    assert report.status == "soft"
    assert "the picture at phone width (light) is larger than 2 MB, so it is not attached" in report.soft
    assert [im["name"] for im in report.images] == ["tablet", "desktop", "desktop-dark"]
    checks = releases.app_release_dir(row) / app_render.CHECKS_DIRNAME
    assert not (checks / "phone.jpg").exists() and (checks / "tablet.jpg").exists()


def test_each_call_mints_its_own_token_after_the_check_started(renderer, _tree):
    """A second load (the first never became ready) is a new run of the
    render browser: it gets a token of its own, live at its call, and the
    first is dead by then. No token outlives the job."""
    row, src = _static_app(_tree)
    renderer["answers"] += [_raw(ready=False, banner="Starting Board…"), _raw()]
    asyncio.run(app_render.render_working_tree(row, src, approved=True))
    first, second = renderer["calls"]
    assert first["token"] != second["token"] and first["live"] and second["live"]
    assert rp.verify(first["token"]) is None and rp.verify(second["token"]) is None


def test_the_verdict_matrix(renderer, _tree):
    row, src = _static_app(_tree)
    cases = [
        (_raw(ready=False, frame=False), "hard", "frame never loaded"),
        (_raw(ready=False, banner="Starting Board…"), "hard", "never became ready"),
        (_raw(errors=["TypeError: x is not a function"]), "hard", "uncaught error"),
        (_raw(csp=[{"directive": "script-src", "text": "Refused to load the script"}]), "hard", "script-src"),
        (_raw(csp=[{"directive": "img-src", "text": "Refused to load the image"}]), "soft", "img-src"),
        (_raw(responses=[{"url": "/v1/apps/x/client/abc/app.js", "status": 404, "server": ""}]), "hard", "answered 404"),
        (_raw(responses=[{"url": "/v1/apps/x/api/state", "status": 500, "server": ""}]), "hard", "API answered 500"),
        # The app's own API with a /client/ path is the API, not an asset.
        (_raw(responses=[{"url": "/v1/apps/x/api/client/42", "status": 404, "server": ""}]), "soft", "API answered 404"),
        (_raw(responses=[{"url": "/v1/apps/x/api/state", "status": 503, "server": "starting"}]), "ok", ""),
        (_raw(console=[{"level": "error", "text": "boom"}]), "soft", "console.error: boom"),
        (_raw(failed_requests=[{"url": "https://cdn.example/x.js", "reason": "blocked"}]), "soft", "request failed"),
        # A page wider than the phone scrolls sideways: measured, not seen.
        (_raw(pages=[{"width": 390, "theme": "light", "jpeg_b64": JPEG, "bytes": 22, "overflow": 140},
                     {"width": 1280, "theme": "light", "jpeg_b64": JPEG, "bytes": 22, "overflow": 6}]),
         "soft", "runs 140 px past the edge at phone width"),
    ]
    for raw, status, words in cases:
        renderer["answers"].append(raw)
        if not raw["ready"]:
            renderer["answers"].append(raw)   # the one retry
        report = asyncio.run(app_render.render_working_tree(row, src, approved=True))
        assert report.status == status, (raw, report.hard, report.soft)
        assert words in report.summary() or words in " ".join(report.hard + report.soft), (words, report)


def test_an_unapproved_manifest_renders_the_static_page_only(renderer, _tree):
    row, src = _static_app(_tree)
    renderer["answers"] += [_raw(ready=False, banner="Board is waiting for approval.")] * 2
    report = asyncio.run(app_render.render_working_tree(row, src, approved=False))
    assert report.status == "partial" and report.egress is False
    assert "before approval" in report.summary()


def test_no_renderer_means_unavailable_and_nothing_refused(monkeypatch, _tree):
    row, src = _static_app(_tree)

    async def down():
        return False, "file-tools did not answer"
    monkeypatch.setattr(app_render, "renderer_available", down)
    called = []
    monkeypatch.setattr(app_render, "_call_renderer", lambda *a, **k: called.append(1))
    report = asyncio.run(app_render.render_working_tree(row, src, approved=True))
    assert report.status == "unavailable" and "did not answer" in report.reason
    assert not called and rp._live == {}
    # The deploy goes ahead on the static checks alone.
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board"))
    assert out["status"] == "ok" and out["render"]["status"] == "unavailable", out


def test_a_deploy_refuses_a_page_that_fails_and_keeps_one_that_warns(renderer, _tree):
    row, src = _static_app(_tree)
    renderer["answers"] += [_raw(errors=["ReferenceError: boot is not defined"])]
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board"))
    assert out["status"] == "refused" and out["render"]["status"] == "hard", out
    assert "boot is not defined" in out["render"]["hard"][0]
    # The release copy went with the refusal and nothing serves.
    assert releases.release_numbers(task_store.get_app(row["id"])) == []
    renderer["answers"] += [_raw(console=[{"level": "warning", "text": "slow"}])]
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board"))
    assert out["status"] == "ok" and out["release"] == 1 and out["render"]["status"] == "soft", out
    assert renderer["calls"][-1]["path"].startswith(f"/apps/{row['id']}?render=")
    # The rendered copy was release 1 itself, found by its hash.
    sha = renderer["calls"][-1]["path"].split("render=")[1]
    assert releases.find_release_by_sha(task_store.get_app(row["id"]), sha).name == "1"
    # A refused release that changed the manifest leaves the live one's on
    # the row: release 1 keeps its approval, nothing waits on the card.
    live = task_store.get_app(row["id"])
    assert task_store.app_actions_approved(live)
    (src / "app.json").write_text(json.dumps({"title": "Board", "egress": ["api.example.com"]}))
    renderer["answers"] += [_raw(errors=["TypeError: nope"])]
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board"))
    assert out["status"] == "refused", out
    after = task_store.get_app(row["id"])
    assert task_store.app_actions_approved(after) and not after.get("egress")
    assert after["release_sha256"] == live["release_sha256"] and not int(after["pending_release"] or 0)


def test_the_live_release_renders_on_scratch_data(renderer, _tree):
    row, src = _static_app(_tree)
    asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board"))
    row = task_store.get_app(row["id"])
    report = asyncio.run(app_render.render_live(row, approved=True))
    assert report.status == "ok"
    sha = renderer["calls"][-1]["path"].split("render=")[1]
    assert sha == row["release_sha256"]
    fresh = task_store.upsert_app(AGENT, "", None, "empty", title="Empty",
                                  rel_path="workspace/apps/empty", kind="folder")
    report = asyncio.run(app_render.render_live(fresh, approved=True))
    assert report.status == "unavailable" and "no release" in report.reason


def test_a_stale_check_copy_is_swept(renderer, _tree):
    import os
    import time
    row, src = _static_app(_tree)
    base = releases.app_release_dir(row)
    base.mkdir(parents=True, exist_ok=True)
    stale = base / "check-deadbeef"
    stale.mkdir()
    old = time.time() - 2 * app_render.STALE_CHECK_S
    os.utime(stale, (old, old))
    asyncio.run(app_render.render_working_tree(row, src, approved=True))
    assert not stale.exists()


def _live_db(row: dict) -> None:
    import sqlite3
    data = releases.app_data_dir(row)
    data.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data / "app.db")
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES ('a live row')")
    con.commit()
    con.close()


def test_working_tree_renders_take_live_data_only_when_its_code_would_go_live_unreviewed(renderer, _tree):
    """The working tree is code nobody reviewed: a check or a screenshot of
    it runs on a copy of the live database only when a deploy of it would
    go live without a person (the copy's own manifest approved as the row
    stands, the approval switch off on the row and in that app.json), else
    on empty data. The live release itself is always seeded."""
    row, src = _static_app(_tree)
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board"))
    assert out["status"] == "ok", out
    row = task_store.get_app(row["id"])
    _live_db(row)
    assert asyncio.run(app_render.render_working_tree(row, src, approved=True)).seeded is True
    # The approval switch on: every deploy waits for a person.
    switched = task_store.set_deploy_state(row["id"], requires_approval=True)
    assert asyncio.run(app_render.render_working_tree(switched, src, approved=True)).seeded is False
    assert asyncio.run(app_render.render_live(switched, approved=True)).seeded is True
    row = task_store.set_deploy_state(row["id"], requires_approval=False)
    # A working tree that adds an action nobody approved yet, or turns the
    # switch on in its own app.json; and one whose app.json would not deploy.
    me = {"id": "me", "label": "Me", "type": "platform", "method": "viewer.me"}
    for doc in ({"title": "Board", "actions": [me]}, {"title": "Board", "deploy_requires_approval": True},
                {"title": "Board", "unknown_key": 1}):
        (src / "app.json").write_text(json.dumps(doc))
        assert asyncio.run(app_render.render_working_tree(row, src, approved=True)).seeded is False, doc
    assert asyncio.run(app_render.render_live(row, approved=True)).seeded is True
    (src / "app.json").write_text(json.dumps({"title": "Board"}))
    assert asyncio.run(app_render.render_working_tree(row, src, approved=True)).seeded is True


def test_a_working_tree_that_adds_a_server_renders_on_empty_data_with_no_site(renderer, _tree, monkeypatch):
    """check_app and screenshot_app on a working tree whose server the live
    release has not: code a person has not approved, so empty data and
    none of the approved sites for its check instance."""
    from types import SimpleNamespace
    row, src = _static_app(_tree)
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board"))
    assert out["status"] == "ok", out
    row = task_store.get_app(row["id"])
    _live_db(row)
    assert asyncio.run(app_render.render_working_tree(row, src, approved=True)).seeded is True
    hosts: list = []

    async def start(row, name=app_supervisor.LIVE, *, release_dir=None, data_dir=None, allow_hosts=None,
                    log=True):
        hosts.append(allow_hosts)
        return SimpleNamespace(state="up")

    async def stop(*a, **kw):
        return None

    monkeypatch.setattr(app_supervisor, "start", start)
    monkeypatch.setattr(app_supervisor, "stop", stop)
    (src / "server").mkdir()
    (src / "server" / "index.ts").write_text("Bun.serve({ fetch: () => new Response('ok') });\n")
    report = asyncio.run(app_render.render_working_tree(row, src, approved=True))
    assert report.seeded is False and report.egress is False and hosts == [[]], (report, hosts)


def test_a_working_tree_that_changes_the_server_of_an_app_with_secrets_renders_on_empty_data(
        renderer, _tree, monkeypatch):
    """check_app on a working tree that changes the server of an app whose
    app.json declares a secret: its release would wait for a person, so its
    check runs on empty data with no site. The same server unchanged runs on
    the copy of the live data."""
    from types import SimpleNamespace
    hosts: list = []

    async def start(row, name=app_supervisor.LIVE, *, release_dir=None, data_dir=None, allow_hosts=None,
                    log=True):
        if name == app_supervisor.CHECK:
            hosts.append(allow_hosts)
        return SimpleNamespace(state="up")

    async def stop(*a, **kw):
        return None

    monkeypatch.setattr(app_supervisor, "start", start)
    monkeypatch.setattr(app_supervisor, "stop", stop)
    # A server that brings the app's secrets is a manager's to approve.
    task_store.upsert_user("alice-sub", "alice-sub@test.com", "Alice", "member")
    task_store.add_user_agent("alice-sub", AGENT, "manager", "test")
    row, src = _static_app(_tree)
    (src / "app.json").write_text(json.dumps(
        {"title": "Board", "secrets": [{"name": "PAY_KEY", "required": False, "env": True}]}))
    (src / "server").mkdir()
    (src / "server" / "index.ts").write_text("Bun.serve({ fetch: () => new Response('1') });\n")

    async def first() -> None:
        one = await app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board")
        assert one["status"] == "pending approval", one
        await app_deploy.approve_pending(task_store.get_app(row["id"]), "alice-sub")

    asyncio.run(first())
    row = task_store.get_app(row["id"])
    _live_db(row)
    assert asyncio.run(app_render.render_working_tree(row, src, approved=True)).seeded is True
    hosts.clear()
    (src / "server" / "index.ts").write_text("Bun.serve({ fetch: () => new Response('2') });\n")
    report = asyncio.run(app_render.render_working_tree(row, src, approved=True))
    assert report.seeded is False and report.egress is False and hosts == [[]], (report, hosts)


def test_a_working_tree_is_judged_on_the_row_as_it_stands_under_the_lock(renderer, _tree, monkeypatch):
    """check_app is handed a row read before a person's Roll back took the
    live server away: the render reads the row again under the lock, so the
    working tree's server counts as arriving, with no seed and no site."""
    from types import SimpleNamespace
    hosts: list = []

    async def start(row, name=app_supervisor.LIVE, *, release_dir=None, data_dir=None, allow_hosts=None,
                    log=True):
        if name == app_supervisor.CHECK:
            hosts.append(allow_hosts)
        return SimpleNamespace(state="up")

    async def stop(*a, **kw):
        return None

    monkeypatch.setattr(app_supervisor, "start", start)
    monkeypatch.setattr(app_supervisor, "stop", stop)
    row, src = _static_app(_tree)

    async def releases_one_and_two() -> dict:
        one = await app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board")
        assert one["status"] == "ok", one
        (src / "server").mkdir()
        (src / "server" / "index.ts").write_text("Bun.serve({ fetch: () => new Response('ok') });\n")
        two = await app_deploy.deploy_folder(AGENT, "", None, "board", src, "workspace/apps/board")
        assert two["status"] == "pending approval", two
        await app_deploy.approve_pending(task_store.get_app(row["id"]), "alice-sub")
        stale = task_store.get_app(row["id"])
        await app_deploy.rollback_folder(stale, by_person=True)
        return stale

    stale = asyncio.run(releases_one_and_two())
    assert releases.current_number(task_store.get_app(row["id"])) == 1
    _live_db(task_store.get_app(row["id"]))
    hosts.clear()
    report = asyncio.run(app_render.render_working_tree(stale, src, approved=True))
    assert report.seeded is False and report.egress is False and hosts == [[]], (report, hosts)

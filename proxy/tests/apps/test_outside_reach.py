"""What an app opens to an outside person: its list, read from the release
that serves, and every road of a link and of an outside call judged by
``services/apps/outside_reach``.

Load-bearing: a list names routes and state keys and nothing else reaches
the app; the list that counts is the live release's, never a manifest that
waits; a list that cannot be read opens nothing; an app with no list serves
no outside person and its link answers as a gone one, but for its own plain
page; a release, a roll back and an import with no list
are refused before anything is written while a link or a pick stands; every
route of a link is judged or named as reaching no app data.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from api.apps import app_outside, app_proxy
from api.sharing import external
from app import app
from auth.providers import UserContext, get_current_user
from services.apps import (
    app_deploy,
    app_supervisor,
    app_tokens,
    outside_reach,
    releases,
)
from services.apps.outside_reach import (
    CLOSED,
    FILE,
    LISTED,
    NOLIST,
    ROLLED_BACK,
    Serving,
)
from services.mcp import outside_picks
from storage import database as task_store
from storage.sharing import share_store

client = TestClient(app)

AGENT = "reach-agent"
OWNER = "reach-owner"
TOKEN = "reach-link-token-0123456789abcdef"
LISTED_APP = {"external": {"reach": {"routes": ["/slots", "/book", "/live"], "state": ["public"]},
                           "challenge": ["/book"]}}


def _user() -> UserContext:
    return UserContext(sub=OWNER, email=f"{OWNER}@test.com", name=OWNER, role="member", agents=[AGENT],
                       agent_roles={AGENT: "manager"})


@pytest.fixture(autouse=True)
def _ground(tmp_path, monkeypatch):
    from api.apps import apps as apps_api
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", tmp_path.resolve())
    from storage.agents import agent_store
    if not agent_store.get_agent(AGENT):
        agent_store.create_agent(AGENT, "Reach", created_by="user-admin")
    task_store.upsert_user(OWNER, f"{OWNER}@test.com", "Owner", "member")
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", ("owner", OWNER))
        conn.commit()
    task_store.add_user_agent(OWNER, AGENT, "manager", "test")
    apps_api._fire_rate.clear()
    app_proxy._buckets.clear()
    app_proxy._ws_counts.clear()
    outside_reach.forget()
    outside_reach._refused.clear()
    client.cookies.clear()
    app.dependency_overrides[get_current_user] = _user
    yield
    app.dependency_overrides.pop(get_current_user, None)
    app_supervisor._instances.clear()
    app_supervisor._locks.clear()
    outside_reach.forget()


class _Upstream(BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_GET(self):
        type(self).hits.append(self.path)
        payload = json.dumps({"path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        # Words an upstream addresses to a gateway in front of the install.
        self.send_header("X-Accel-Redirect", "/internal/secret")
        self.send_header("X-Sendfile", "/etc/hostname")
        self.end_headers()
        self.wfile.write(payload)

    do_POST = do_GET

    def log_message(self, *a):
        pass


@pytest.fixture
def upstream():
    _Upstream.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()


def _write(src: Path, manifest: dict, files: dict[str, str] | None = None) -> None:
    for rel, text in {"app.json": json.dumps(manifest), "client/index.html": "<p>reach</p>",
                      "server/index.ts": "export {}", **(files or {})}.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _folder_app(manifest: dict, slug: str = "board") -> dict:
    """A shared folder app whose live release carries ``manifest``, its
    blocks on the row as an approved deploy leaves them."""
    m = app_deploy.validate_app_json(manifest, AGENT, shared=True)
    row = task_store.upsert_app(AGENT, "", None, slug, title=slug.title(), rel_path=f"workspace/apps/{slug}",
                                kind="folder", blocks=m.blocks(), actions_json=m.actions_json)
    src = config.AGENTS_DIR / AGENT / row["rel_path"]
    _write(src, manifest)
    rel, sha, _n = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    task_store.approve_app_actions(row["id"], task_store.manifest_sig(row), OWNER)
    return task_store.get_app(row["id"])


def _install(row: dict, port: int) -> None:
    inst = app_supervisor.Instance(row_id=row["id"], name="live", row=row,
                                   release_dir=config.AGENTS_DIR, data_dir=config.AGENTS_DIR,
                                   host_port=port, state="up", entry="server/index.ts")
    inst.token = app_tokens.mint(row["id"], app_tokens.PURPOSE_LAUNCH, {"sub": "x"}, 3600)
    app_supervisor._instances[(row["id"], "live")] = inst


def _link(row: dict, token: str = TOKEN) -> dict:
    return share_store.create_external_share(target_kind="app", target_id=row["id"], created_by=OWNER,
                                             token_hash=external.token_hash(token), public=True,
                                             allow_actions=True)


def _claim(token: str = TOKEN) -> dict:
    r = client.post(f"/s/{token}/viewer-token")
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


# ── the list in app.json ────────────────────────────────────────────────────


@pytest.mark.parametrize("block", [
    {"routes": ["/"]}, {"routes": ["slots"]}, {"routes": ["/a/../b"]}, {"routes": ["/a//b"]},
    {"routes": ["/a/"]}, {"routes": ["/_handler/x"]}, {"routes": ["/a b"]}, {"routes": ["/a%2Fb"]},
    {"routes": [f"/r{i}" for i in range(33)]}, {"routes": "/slots"}, {"state": ["a.b"]},
    {"state": [""]}, {"state": [7]}, {"media": "yes"}, {"media": 1}, {"routes": [], "other": 1}, [],
])
def test_a_list_names_only_routes_and_state_keys(block):
    out, why = outside_reach.validate_reach(block)
    assert out is None and why


def test_a_list_is_kept_in_its_canonical_form():
    out, why = outside_reach.validate_reach({"routes": ["/slots", "/book", "/slots"], "state": ["public"]})
    assert why == "" and out == {"routes": ["/slots", "/book"], "state": ["public"]}
    assert outside_reach.validate_reach({}) == ({}, "")
    assert app_deploy.validate_external({"reach": {}}) == {"reach": {}}
    # Media is kept only when true: a list without it keeps its form.
    assert outside_reach.validate_reach({"media": True}) == ({"media": True}, "")
    assert outside_reach.validate_reach({"routes": ["/a"], "media": False}) == ({"routes": ["/a"]}, "")


def test_a_bot_check_names_only_routes_outside_people_reach():
    with pytest.raises(app_deploy.DeployError, match="/register is not a route outside people reach"):
        app_deploy.validate_external({"reach": {"routes": ["/slots"]}, "challenge": ["/register"]})
    ok = app_deploy.validate_external({"reach": {"routes": ["/book"]}, "challenge": ["/book/now", "/"]})
    assert ok["challenge"] == ["/book/now", "/"]
    # With no list the bot check stays as it was.
    assert app_deploy.validate_external({"challenge": ["/register"]}) == {"challenge": ["/register"]}


# ── the path rule ───────────────────────────────────────────────────────────


def test_a_route_admits_itself_one_slash_and_below_on_whole_segments():
    found = Serving(LISTED, routes=("/owner", "/slots"))
    row = {"id": "x", "release_sha256": "s"}
    for path in ("/owner", "/owner/", "/owner/x", "/owner/x/y", "/slots"):
        assert outside_reach.admit(row, outside_reach.ROUTE, path, found=found) == "", path
    for path in ("/ownerx", "/Owner", "/slot", "/", "", "/other", "slots"):
        assert outside_reach.admit(row, outside_reach.ROUTE, path, found=found), path


def test_a_route_is_refused_before_the_list():
    found = Serving(LISTED, routes=("/public",))
    row = {"id": "x"}
    for path in ("/public//x", "/public/a?b", "/public/a#b", "/public/%2e%2e/x", "/public/../admin",
                 "/public/a\\b", "/_handler/public", "/public/%2Fx"):
        assert outside_reach.admit(row, outside_reach.ROUTE, path, found=found), path


def test_the_bot_check_and_the_list_share_one_path_rule():
    found = Serving(LISTED, routes=("/book",), challenge=("/register",))
    assert outside_reach.challenge_path(found, "/register") and outside_reach.challenge_path(found, "/register/")
    assert outside_reach.challenge_path(found, "/register/step-two")
    assert outside_reach.challenge_path(found, "/register/?x=1")
    assert not outside_reach.challenge_path(found, "/registered") and not outside_reach.challenge_path(found, "/login")
    assert outside_reach.challenge_path(Serving(LISTED, challenge=("/",)), "/anything")


# ── what each state opens ───────────────────────────────────────────────────


def test_the_state_carries_the_listed_keys_only():
    doc = {"public": {"open": True}, "members": ["anna"], "price": 3}
    assert outside_reach.outside_state({}, doc, found=Serving(LISTED, keys=("public", "absent"))) == \
        {"public": {"open": True}}
    assert outside_reach.outside_state({}, doc, found=Serving(LISTED)) == {}
    assert outside_reach.outside_state({}, doc, found=Serving(FILE)) == doc


@pytest.mark.parametrize(("state", "method", "route"), [
    (LISTED, True, True), (FILE, False, False), (NOLIST, False, False), (CLOSED, False, False),
    (ROLLED_BACK, False, False), (outside_reach.RECORD, False, False),
])
def test_what_each_serving_state_opens(state, method, route):
    found = Serving(state, routes=("/a",))
    row = {"id": "x", "release_sha256": "sha"}
    assert (outside_reach.admit(row, outside_reach.METHOD, found=found) == "") is method
    assert (outside_reach.admit(row, outside_reach.ROUTE, "/a", found=found) == "") is route
    assert outside_reach.admit(row, outside_reach.ROUTE, "/b", found=found)
    # The client road opens the live release's hash of a listed app alone.
    assert (outside_reach.admit(row, outside_reach.CLIENT, "sha", found=found) == "") is (state == LISTED)
    assert outside_reach.admit(row, outside_reach.CLIENT, "other", found=found)
    assert outside_reach.shut_by(row, found=found) == ("" if state in (LISTED, FILE) else state)
    assert outside_reach.may_open(row, outside_reach.LINK, found=found) is (state in (LISTED, FILE))
    assert outside_reach.may_open(row, outside_reach.PICK, found=found) is (state == LISTED)
    # The media road needs a list that names media.
    assert outside_reach.admit(row, outside_reach.MEDIA, found=found)
    media = Serving(state, media=True)
    assert (outside_reach.admit(row, outside_reach.MEDIA, found=media) == "") is (state == LISTED)


@pytest.mark.parametrize("version", ["2.0.0", "2.1.0", "2.2.0", "9.9.9", ""])
def test_an_app_with_no_list_serves_nothing_whatever_the_version(monkeypatch, version):
    monkeypatch.setattr(config, "PINNED_OTODOCK_VERSION", version)
    row = _folder_app({})
    assert outside_reach.serving(row).state == NOLIST
    assert outside_reach.shut_by(row) == NOLIST
    for road in (outside_reach.ROUTE, outside_reach.METHOD):
        assert outside_reach.admit(row, road, "/x")


def test_nothing_reads_the_install_s_version():
    import inspect
    assert "PINNED_OTODOCK_VERSION" not in inspect.getsource(outside_reach)
    assert not hasattr(outside_reach, "config")


# ── the serving release ─────────────────────────────────────────────────────


def test_the_list_is_the_serving_release_s_never_a_waiting_one():
    row = _folder_app({"files": {"read": ["workspace/films"]}})
    assert outside_reach.serving(row).state == NOLIST
    # A deploy writes the waiting manifest onto the row before anyone
    # approves it: its list serves nothing.
    waiting = app_deploy.validate_app_json({**LISTED_APP, "files": {"read": ["workspace/films"]}}, AGENT,
                                           shared=True)
    task_store.upsert_app(AGENT, "", None, "board", blocks=waiting.blocks(), actions_json=waiting.actions_json)
    row = task_store.set_deploy_state(row["id"], deploy_state=task_store.DEPLOY_PENDING, pending_release=9)
    assert outside_reach.serving(row).state == NOLIST
    # The release that carries the list goes live: it serves.
    src = config.AGENTS_DIR / AGENT / row["rel_path"]
    _write(src, {**LISTED_APP, "files": {"read": ["workspace/films"]}})
    rel, sha, _n = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    found = outside_reach.serving(row)
    assert found.state == LISTED and found.routes == ("/slots", "/book", "/live") and found.keys == ("public",)
    assert found.challenge == ("/book",)


def test_media_is_read_from_the_release_that_serves():
    """A waiting release that adds media opens nothing; once it serves,
    the media road opens; a release that drops it closes it again."""
    row = _folder_app(LISTED_APP, slug="tube")
    assert outside_reach.admit(row, outside_reach.MEDIA)
    with_media = {"external": {"reach": {"routes": ["/slots"], "media": True}}}
    row = _waiting(row, with_media)
    assert outside_reach.admit(row, outside_reach.MEDIA)
    from services.apps import manifest as _mf
    assert _mf.parse_external(row)["reach"]["media"] is True
    src = config.AGENTS_DIR / AGENT / row["rel_path"]
    _write(src, with_media)
    rel, sha, _n = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    found = outside_reach.serving(row)
    assert found.media is True and outside_reach.admit(row, outside_reach.MEDIA, found=found) == ""


def test_a_link_is_judged_by_its_share_and_its_claim_carries_the_password_in_force():
    """``link_serves`` is the token lookup's own gate, for a caller that has
    only the share; the claim's ``ph`` follows a password change."""
    row = _folder_app(LISTED_APP)
    made = _link(row)
    share = share_store.get_share(made["id"])
    assert external.link_serves(share)[0]["id"] == made["id"] == external.load_live_link(TOKEN)[0]["id"]
    claim = external._external_claim(share, row, "")
    first = app_tokens.verify(claim["token"], row["id"], app_tokens.PURPOSE_VIEWER)["ph"]
    assert first == external.password_tag(share)
    share_store.set_password_hash(made["id"], "$2b$12$another-password-hash")
    share = share_store.get_share(made["id"])
    assert external.password_tag(share) != first
    (releases.live_release_dir(row) / "app.json").write_text("{not json")
    outside_reach.forget(row["id"])
    assert external.link_serves(share) is None and external.load_live_link(TOKEN) is None
    share_store.revoke_share(made["id"])
    assert external.link_serves(share_store.get_share(made["id"])) is None


# ── a visitor's media, at the link's own address ─────────────────────────

MEDIA_LIST = {"external": {"reach": {"routes": ["/slots"], "media": True}}}
CLIP = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 4096


def _copy_in(row: dict, folder: str = "workspace/films", data: bytes = CLIP) -> dict:
    """A media copy put into ``row``'s media from ``folder``, as a person's put leaves it."""
    from services.apps import app_media_store
    src = config.AGENTS_DIR / AGENT / folder / "cut.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(data)
    fd = os.open(src, os.O_RDONLY)
    try:
        return app_media_store.put(row, fd, os.fstat(fd), title="cut.mp4", folder=folder, by=OWNER)
    finally:
        os.close(fd)


def _visit_address(row: dict, name: str, share: dict, *, viewer: str = "", tag: str | None = None,
                   token: str = TOKEN, kind: str = "video") -> str:
    """The address a visitor's page loads: the link's own, then what
    ``media.link`` answers for the visitor."""
    from services.apps import app_media_store, media_links
    link, _lease = media_links.issue_app(
        row["id"], name, kind, viewer_key=viewer or f"link:{share['id']}", judged_at=int(time.time()),
        share_id=share["id"], password_tag=external.password_tag(share) if tag is None else tag)
    media = app_media_store.open_copy(row, name)
    os.close(media.fd)
    return f"/s/{token}/{link.address(media.stat)}"


@pytest.fixture
def visits():
    from api.apps import app_media
    from services.apps import call_rate, media_links
    media_links.reset()
    call_rate.reset()
    app_media._places.clear()
    app_media._per_link.clear()
    yield
    media_links.reset()
    call_rate.reset()
    app_media._places.clear()
    app_media._per_link.clear()


def test_a_visitor_is_shown_a_copy_at_the_link_s_own_address(visits, monkeypatch):
    row = _folder_app(MEDIA_LIST, slug="tube")
    share = share_store.get_share(_link(row)["id"])
    copy = _copy_in(row)
    url = _visit_address(row, copy["name"], share)
    assert url.startswith(f"/s/{TOKEN}/app-media?v=")
    r = client.get(url, headers={"Sec-Fetch-Dest": "video"})
    assert r.status_code == 200 and r.content == CLIP
    assert r.headers["cache-control"] == "private, no-store" and r.headers["x-content-type-options"] == "nosniff"
    assert client.head(url).status_code == 200
    assert client.get(url, headers={"Sec-Fetch-Dest": "document"}).status_code == 404
    # The visitor's secret on the member's route, and a member's secret
    # here, answer the same 404.
    from services.apps import media_links
    secret = url.split("t=")[1]
    assert client.get(f"/v1/apps/{row['id']}/client/media?t={secret}").status_code == 404
    mine, _ = media_links.issue_app(row["id"], copy["name"], "video", viewer_key=OWNER, judged_at=int(time.time()))
    assert client.get(f"/s/{TOKEN}/app-media?t={mine.secret}").status_code == 404


def test_a_member_s_address_never_answers_at_a_link_even_where_it_plays(visits):
    """The app declares media.link, so the member's own address plays on the
    member's route: at the link's address it is still refused."""
    from services.apps import media_links
    row = _folder_app({**MEDIA_LIST, "actions": [{"id": "show", "label": "Show", "type": "platform",
                                                  "method": "media.link"}]}, slug="tube")
    _link(row)
    copy = _copy_in(row)
    mine, _ = media_links.issue_app(row["id"], copy["name"], "video", viewer_key=OWNER, judged_at=int(time.time()))
    from services.apps import app_media_store
    media = app_media_store.open_copy(row, copy["name"])
    os.close(media.fd)
    address = mine.address(media.stat)
    assert client.get(address, headers={"Sec-Fetch-Dest": "video"}).status_code == 200
    assert client.get(f"/s/{TOKEN}/app-media?t={mine.secret}", headers={"Sec-Fetch-Dest": "video"}).status_code == 404


@pytest.mark.parametrize("change", ["another link", "revoked", "suspended", "expired", "password", "old password",
                                    "no media", "unreadable", "removed", "app hidden"])
def test_a_visitor_s_address_ends_with_its_link_its_password_the_list_and_the_copy(visits, monkeypatch, change):
    row = _folder_app(MEDIA_LIST, slug="tube")
    share = share_store.get_share(_link(row)["id"])
    copy = _copy_in(row)
    token, tag = TOKEN, None
    if change == "another link":
        _link(row, "another-link-token-0123456789abcdef")
        token = "another-link-token-0123456789abcdef"
    elif change == "old password":
        tag = "0123456789abcdef"
    url = _visit_address(row, copy["name"], share, token=token, tag=tag)
    if change == "revoked":
        share_store.revoke_share(share["id"])
    elif change == "suspended":
        share_store.set_share_state(share["id"], "suspended")
    elif change == "expired":
        share_store.set_share_expiry(share["id"], "2020-01-01T00:00:00+00:00")
    elif change == "password":
        share_store.set_password_hash(share["id"], "$2b$12$a-new-password-hash")
    elif change == "no media":
        src = config.AGENTS_DIR / AGENT / row["rel_path"]
        _write(src, {"external": {"reach": {"routes": ["/slots"]}}})
        rel, sha, _n = releases.cut_folder_release(row, src)
        task_store.set_app_release(row["id"], rel, sha)
        outside_reach.forget(row["id"])
    elif change == "unreadable":
        (releases.live_release_dir(row) / "app.json").write_text("{not json")
        outside_reach.forget(row["id"])
    elif change == "removed":
        from services.apps import app_media_store
        app_media_store.remove(row, copy["name"], by="u1")
    elif change == "app hidden":
        task_store.set_app_hidden(row["id"], True)
    assert client.get(url, headers={"Sec-Fetch-Dest": "video"}).status_code == 404


def test_a_roll_back_nobody_approved_shows_a_visitor_no_media(visits, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification",
                        AsyncMock(return_value=[]))
    row, src = _live("tube", {"title": "Tube", "external": {"reach": {"routes": ["/a", "/b"], "media": True}}})
    (src / "app.json").write_text(json.dumps({"title": "Tube", "external": {"reach": {"routes": ["/a"],
                                                                                       "media": True}}}))
    out = _deploy("tube", src)
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    row = task_store.get_app(row["id"])
    share = share_store.get_share(_link(row)["id"])
    copy = _copy_in(row)
    url = _visit_address(row, copy["name"], share)
    assert client.get(url).status_code == 200
    asyncio.run(app_deploy.rollback_folder(row, by_person=True, by_sub=OWNER))
    assert outside_reach.serving(task_store.get_app(row["id"])).state == ROLLED_BACK
    assert client.get(url).status_code == 404


def test_a_visitor_s_answer_that_runs_long_ends_when_the_link_does(visits, monkeypatch):
    from api.apps import app_media
    from services.apps import media_links
    row = _folder_app(MEDIA_LIST, slug="tube")
    share = share_store.get_share(_link(row)["id"])
    copy = _copy_in(row, data=CLIP + b"\x00" * 400_000)
    url = _visit_address(row, copy["name"], share)
    link = media_links.find_shared(url.split("t=")[1])
    media = asyncio.run(app_media._judged(link, TOKEN))
    assert media is not None
    media_links.enter(link)
    monkeypatch.setattr(app_media, "RECHECK_S", 0.0)
    response = app_media.JudgedFileResponse(media.fd, media.stat, link=link, token=TOKEN, media_type=media.mime)
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body":
            share_store.revoke_share(share["id"])             # the link ends while the film plays

    scope = {"type": "http", "method": "GET", "headers": [], "path": "/", "query_string": b""}
    asyncio.run(response(scope, receive, send))
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert len(bodies) == 1 and sum(len(b.get("body", b"")) for b in bodies) < len(CLIP) + 400_000
    assert link.in_flight == 0


def test_a_visitor_s_places_and_rate_are_counted_per_link_and_address(visits, monkeypatch):
    from api.apps import app_media
    from services.apps import call_rate, media_links
    row = _folder_app(MEDIA_LIST, slug="tube")
    share = share_store.get_share(_link(row)["id"])
    copy = _copy_in(row)
    url = _visit_address(row, copy["name"], share)
    keys: list[str] = []
    real_take = call_rate.take

    def take(key, *a, **kw):
        keys.append(key)
        return real_take(key, *a, **kw)

    monkeypatch.setattr(call_rate, "take", take)
    assert client.get(url).status_code == 200
    assert keys == [f"{row['id']}|media|link|{share['id']}|testclient"]
    # The address's own places are its own: full, it waits and is told to
    # come back; another address of the same link is not.
    link = media_links.find_shared(url.split("t=")[1])
    mine = app_media._place_of(link, "testclient")
    assert mine == ("link", share["id"], "testclient") != app_media._place_of(link, "203.0.113.9")
    gate = app_media._places[mine] = call_rate.Gate(app_media.IN_FLIGHT_PER_VIEWER)
    gate.busy = app_media.IN_FLIGHT_PER_VIEWER
    monkeypatch.setattr(app_media, "IN_FLIGHT_WAIT_S", 0.05)
    assert client.get(url).status_code == 429
    del app_media._places[mine]
    # One link holds at most its answers in flight, whatever the address.
    app_media._per_link[share["id"]] = app_media.IN_FLIGHT_PER_LINK
    assert client.get(url).status_code == 429
    app_media._per_link.clear()
    assert client.get(url).status_code == 200 and not app_media._per_link


def test_a_visitor_saves_a_document_of_the_app_s_media_and_no_page_shows_it(visits):
    from services.apps import app_media_store
    row = _folder_app(MEDIA_LIST, slug="tube")
    share = share_store.get_share(_link(row)["id"])
    src = config.AGENTS_DIR / AGENT / "workspace" / "films" / "terms.pdf"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"%PDF-1.7\n" + b"0" * 64)
    fd = os.open(src, os.O_RDONLY)
    try:
        copy = app_media_store.put(row, fd, os.fstat(fd), title="terms.pdf", folder="workspace/films", by=OWNER)
    finally:
        os.close(fd)
    url = _visit_address(row, copy["name"], share, kind="document")
    r = client.get(url, headers={"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == 'attachment; filename="terms.pdf"'
    assert "access-control-allow-origin" not in r.headers
    for headers in ({"Sec-Fetch-Dest": "iframe"}, {"Sec-Fetch-Dest": "image"},
                    {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "cross-site"}):
        assert client.get(url, headers=headers).status_code == 404, headers


def _server_media(row: dict, bearer: str, claim: str, name: str):
    app.dependency_overrides.pop(get_current_user, None)
    try:
        return client.post(f"/v1/apps/{row['id']}/platform/media.link", json={"args": {"name": name}},
                           headers={"Authorization": f"Bearer {bearer}", "X-OtoDock-Viewer": claim})
    finally:
        app.dependency_overrides[get_current_user] = _user


def test_the_live_server_asks_an_address_for_a_link_s_visitor(visits, monkeypatch):
    """No floor and no manifest of the row: the link and the list of the
    release that serves are the whole rule; the address is the link's own,
    and the visitor's reserve is the link's."""
    from services.apps import call_rate
    row = _folder_app(MEDIA_LIST, slug="tube")
    share = share_store.get_share(_link(row)["id"])
    _install(row, 1)
    bearer = app_supervisor.get(row["id"], "live").token
    claim = _claim()["Authorization"].split(" ", 1)[1]
    copy = _copy_in(row)
    paced: list[str] = []
    real = call_rate.platform_call
    monkeypatch.setattr(call_rate, "platform_call", lambda app_id, actor, *a: (paced.append(actor),
                                                                                real(app_id, actor, *a)))
    out = _server_media(row, bearer, claim, copy["name"]).json()
    assert out["ok"] and out["result"]["url"].startswith("app-media?v="), out
    assert paced == [f"link:{share['id']}"]
    assert client.get(f"/s/{TOKEN}/{out['result']['url']}", headers={"Sec-Fetch-Dest": "video"}).status_code == 200
    # A waiting manifest is read by nobody here.
    _waiting(row, {"external": {"reach": {"routes": ["/slots"]}}})
    assert _server_media(row, bearer, claim, copy["name"]).json()["ok"]
    # A claim made before a password change gets no address after it.
    share_store.set_password_hash(share["id"], "$2b$12$a-new-password-hash")
    assert _server_media(row, bearer, claim, copy["name"]).json() == {"ok": False, "reason": "not available"}


def test_a_visitor_s_address_needs_the_release_that_serves_to_name_media(visits):
    row = _folder_app(LISTED_APP, slug="tube")
    _link(row)
    _install(row, 1)
    copy = _copy_in(row)
    claim = _claim()["Authorization"].split(" ", 1)[1]
    out = _server_media(row, app_supervisor.get(row["id"], "live").token, claim, copy["name"]).json()
    assert out == {"ok": False, "reason": "not available"}


def test_the_serving_release_s_folders_read_as_the_row_stores_them():
    row = _folder_app({**LISTED_APP, "files": {"read": [" workspace/films/ "]}}, slug="films")
    assert row["files"] and outside_reach.serving(row).files == row["files"]


def test_a_release_that_cannot_be_read_opens_nothing():
    row = _folder_app(LISTED_APP)
    _link(row)
    assert external.load_live_link(TOKEN) is not None
    live = releases.live_release_dir(row)
    (live / "app.json").write_text("{not json")
    outside_reach.forget(row["id"])
    assert outside_reach.serving(row).state == CLOSED
    assert external.load_live_link(TOKEN) is None
    assert outside_reach.shut_by(row) == CLOSED
    assert client.get(f"/s/{TOKEN}/client/{row['release_sha256']}/index.html").status_code == 404
    no_release = task_store.upsert_app(AGENT, "", None, "fresh", rel_path="workspace/apps/fresh", kind="folder")
    assert outside_reach.serving(no_release).state == CLOSED


def test_a_release_that_cannot_be_read_is_named_in_the_log_once(caplog):
    row = _folder_app(LISTED_APP)
    (releases.live_release_dir(row) / "app.json").write_text("{not json")
    outside_reach.forget(row["id"])
    outside_reach._warned.clear()
    with caplog.at_level("WARNING", logger="otodock.apps"):
        for _ in range(3):
            assert outside_reach.serving(row).state == CLOSED
    assert sum("cannot be read" in r.getMessage() for r in caplog.records) == 1


def test_a_roll_back_record_that_cannot_be_read_is_named_in_the_log_once(caplog):
    row = _folder_app(LISTED_APP)
    (releases.app_release_dir(row) / releases.ROLLED_BACK_NAME).write_text("not a number")
    outside_reach.forget(row["id"])
    outside_reach._warned.clear()
    with caplog.at_level("WARNING", logger="otodock.apps"):
        for _ in range(3):
            assert outside_reach.serving(row).state == outside_reach.RECORD
    assert sum("record of its roll back cannot be read" in r.getMessage() for r in caplog.records) == 1


def test_two_faults_of_one_release_are_each_named_in_the_log_once(caplog):
    row = _folder_app(LISTED_APP)
    (releases.app_release_dir(row) / releases.ROLLED_BACK_NAME).write_text("not a number")
    outside_reach.forget(row["id"])
    outside_reach._warned.clear()
    with caplog.at_level("WARNING", logger="otodock.apps"):
        for _ in range(2):
            assert outside_reach.serving(row).state == outside_reach.RECORD
        (releases.live_release_dir(row) / "app.json").write_text("{ not json")
        outside_reach.forget(row["id"])
        for _ in range(2):
            assert outside_reach.serving(row).state == outside_reach.CLOSED
    said = [r.getMessage() for r in caplog.records]
    assert sum("record of its roll back cannot be read" in m for m in said) == 1
    assert sum("app.json cannot be read" in m for m in said) == 1


def test_a_single_file_app_keeps_its_reach():
    row = task_store.upsert_app(AGENT, "", None, "menu", rel_path="workspace/apps/menu.html")
    assert outside_reach.serving(row).state == FILE
    assert outside_reach.outside_state(row, {"a": 1}) == {"a": 1}


# ── the roads of a link ─────────────────────────────────────────────────────


def test_a_listed_app_s_link_reaches_its_listed_routes_and_nothing_else(upstream):
    row = _folder_app(LISTED_APP)
    _install(row, upstream.server_port)
    _link(row)
    bearer = _claim()
    r = client.get(f"/s/{TOKEN}/api/slots?day=1", headers=bearer)
    assert r.status_code == 200 and r.json()["path"] == "/slots?day=1"
    # The app's word to a gateway in front of the install ends here.
    assert "x-accel-redirect" not in r.headers and "x-sendfile" not in r.headers
    assert client.get(f"/s/{TOKEN}/api/slots/", headers=bearer).status_code == 200
    seen = len(_Upstream.hits)
    for path in ("owner/settings", "slotsx", "Slots", "api/slots", ""):
        r = client.get(f"/s/{TOKEN}/api/{path}", headers=bearer)
        assert r.status_code == 404 and r.json()["detail"] == "not open to outside people", path
    assert len(_Upstream.hits) == seen, "an unlisted route never reaches the app"


def test_a_listed_app_s_socket_opens_only_on_a_listed_path(upstream, monkeypatch):
    row = _folder_app(LISTED_APP)
    _install(row, upstream.server_port)
    _link(row)
    token = _claim()["Authorization"].split(" ", 1)[1]
    bridged: list[str] = []

    async def _bridge(ws, row_, path, caller):
        bridged.append(path)
        await ws.close(code=1000)

    monkeypatch.setattr(app_proxy, "bridge_ws", _bridge)
    for path, opens in (("/ws/live", True), ("/ws/owner", False), ("/ws", False)):
        with client.websocket_connect(f"/s/{TOKEN}{path}") as ws:
            ws.send_text(json.dumps({"type": "auth", "token": token}))
            msg = ws.receive()
        assert (msg.get("code") == 1000) is opens, (path, msg)
        if not opens:
            assert msg.get("code") == 1008 and msg.get("reason") == "not open to outside people"
    assert bridged == ["live"]


def test_a_listed_app_s_link_reads_only_the_listed_keys_of_its_state():
    row = _folder_app(LISTED_APP)
    _link(row)
    task_store.write_app_state(row["id"], {"public": {"open": True}, "members": ["anna"]}, replace=True)
    state = client.get(f"/s/{TOKEN}/state").json()
    assert state["doc"] == {"public": {"open": True}} and state["rev"] > 0
    # A list that names no key shows nothing, its revision included.
    quiet = _folder_app({"external": {"reach": {"routes": ["/slots"]}}}, slug="quiet")
    _link(quiet, token=TOKEN + "q")
    task_store.write_app_state(quiet["id"], {"members": ["anna"]}, replace=True)
    assert client.get(f"/s/{TOKEN}q/state").json() == {"doc": {}, "rev": 0}


def test_a_link_reaches_the_live_release_s_files_alone():
    """The page's files ride the release hash alone: an older release's
    hash, kept for a roll back, opens nothing on a link."""
    row = _folder_app(LISTED_APP)
    src = config.AGENTS_DIR / AGENT / row["rel_path"]
    shas = []
    for text in ("console.log('one')", "console.log('two')"):
        _write(src, LISTED_APP, {"client/app.js": text})
        rel, sha, _n = releases.cut_folder_release(row, src)
        row = task_store.set_app_release(row["id"], rel, sha)
        shas.append(sha)
    old_sha, new_sha = shas
    _link(row)
    assert old_sha != new_sha and releases.find_release_by_sha(row, old_sha) is not None
    r = client.get(f"/s/{TOKEN}/client/{new_sha}/app.js")
    assert r.status_code == 200 and r.text == "console.log('two')"
    assert client.get(f"/s/{TOKEN}/client/{old_sha}/app.js").status_code == 404


def test_a_2_0_0_link_shows_nothing_until_its_list(upstream):
    """A 2.0.0 app and its link, as 2.0.0 stored them (no list): every road
    answers as a revoked link's, but for the page, which is a plain one of its
    own; the release that brings a list brings the link back."""
    row = _folder_app({"external": {"links": ["checkout.stripe.com"], "challenge": ["/register"]}})
    assert json.loads(row["external"]) == {"links": ["checkout.stripe.com"], "challenge": ["/register"]}
    _install(row, upstream.server_port)
    _link(row)
    gone = "gone-link-token-0123456789abcdef0"
    share_store.revoke_share(_link(row, token=gone)["id"])
    page = client.get(f"/s/{TOKEN}")
    assert page.status_code == 404 and "This page is not open right now." in page.text
    assert row["title"] not in page.text and "<script" not in page.text
    assert "no-store" in page.headers["cache-control"]
    sha = row["release_sha256"]
    roads = [("get", f"/client/{sha}/", None), ("get", f"/client/{sha}/index.html", None), ("get", "/html", None),
             ("get", "/state", None), ("post", "/viewer-token", None), ("post", "/unlock", {"password": "x"}),
             ("post", "/session", {"token": "x"}), ("delete", "/session", None), ("get", "/api/slots", None),
             ("post", "/actions/a", {}), ("post", "/actions/batch", {"calls": []})]
    for verb, road, body in roads:
        kw = {"json": body} if body is not None else {}
        a = getattr(client, verb)(f"/s/{TOKEN}{road}", headers={"Origin": "http://testserver"}, **kw)
        b = getattr(client, verb)(f"/s/{gone}{road}", headers={"Origin": "http://testserver"}, **kw)
        assert (a.status_code, a.text) == (b.status_code, b.text), road
    assert _Upstream.hits == []
    # A release with a list brings the link back.
    src = config.AGENTS_DIR / AGENT / row["rel_path"]
    _write(src, LISTED_APP)
    rel, sha2, _n = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha2)
    assert client.get(f"/s/{TOKEN}").status_code == 200
    assert client.get(f"/s/{TOKEN}/api/slots", headers=_claim()).status_code == 200


def test_a_link_whose_raw_path_does_not_carry_its_prefix_reaches_nothing(upstream):
    row = _folder_app(LISTED_APP)
    _install(row, upstream.server_port)
    _link(row)
    bearer = _claim()
    encoded = "".join(f"%{ord(c):02X}" if c.isalpha() else c for c in TOKEN[:3]) + TOKEN[3:]
    assert client.get(f"/s/{encoded}/api/slots", headers=bearer).status_code == 404


def test_every_road_of_a_link_is_judged_or_reaches_no_app_data(upstream, monkeypatch):
    """Every route of the link's router is either driven here over a live
    link and seen asking ``outside_reach``, or named as reaching no app
    data. A route added to the router fails until it is one or the other."""
    row = _folder_app(LISTED_APP)
    _install(row, upstream.server_port)
    _link(row)
    bearer = _claim()
    asked: list[str] = []

    def spy(name):
        real = getattr(outside_reach, name)

        def call(*a, **kw):
            asked.append(name)
            return real(*a, **kw)
        return call

    for name in ("admit", "outside_state", "shut_by"):
        monkeypatch.setattr(outside_reach, name, spy(name))

    async def _bridge(ws, row_, path, caller):
        await ws.close(code=1000)

    monkeypatch.setattr(app_proxy, "bridge_ws", _bridge)
    sha = row["release_sha256"]
    origin = {"Origin": "http://testserver"}
    from services.apps import media_links
    share = share_store.get_share_by_token_hash(external.token_hash(TOKEN))
    visit, _ = media_links.issue_app(row["id"], "AAAAAAAAAAAAAAAAAAAAAA.mp4", "video", viewer_key="link:x",
                                     judged_at=1, share_id=share["id"], password_tag=external.password_tag(share))
    # Each road, driven, and what it must ask: the road's own judgment, or
    # the live link's (``load_live_link``, which asks ``shut_by``).
    judged = {
        "/s/{token}/api/{path:path}": (("get", "/api/slots", None, bearer), "admit"),
        "/s/{token}/ws": (("ws", "/ws", None, bearer), "admit"),
        "/s/{token}/ws/{path:path}": (("ws", "/ws/live", None, bearer), "admit"),
        "/s/{token}/client/{sha}/": (("get", f"/client/{sha}/", None, {}), "admit"),
        "/s/{token}/client/{sha}/{path:path}": (("get", f"/client/{sha}/app.js", None, {}), "admit"),
        "/s/{token}/html": (("get", "/html", None, {}), "admit"),
        "/s/{token}/state": (("get", "/state", None, origin), "outside_state"),
        "/s/{token}/actions/batch": (("post", "/actions/batch", {"calls": []}, origin), "shut_by"),
        "/s/{token}/actions/{action_id}": (("post", "/actions/a", {}, origin), "shut_by"),
        "/s/{token}/session": (("post", "/session", {"token": "x"}, origin), "shut_by"),
        "/s/{token}/app-media": (("get", f"/app-media?t={visit.secret}", None, {}), "admit"),
    }
    no_app_data = {
        "/s/{token}": "the host page: the link's own words and its frame",
        "/s/{token}/unlock": "the password step",
        "/s/{token}/viewer-token": "mints the visitor's claim, reaches nothing by itself",
        "/s/{token}/snapshot": "a chat link's copy",
        "/s/{token}/ui/{media_token}": "a chat link's copy",
        "/s/{token}/media/{media_token}": "a chat link's copy",
        "/s/{token}/{rest:path}": "the catch-all 404",
        "/v1/shares/{share_id}/ui/{token}": "a signed-in reader's chat copy",
    }
    paths = {getattr(r, "path", "") for r in external.router.routes}
    assert paths == set(judged) | set(no_app_data), paths ^ (set(judged) | set(no_app_data))
    for path, ((verb, road, body, headers), door) in judged.items():
        asked.clear()
        if verb == "ws":
            with client.websocket_connect(f"/s/{TOKEN}{road}") as ws:
                ws.send_text(json.dumps({"type": "auth", "token": headers["Authorization"].split(" ", 1)[1]}))
                ws.receive()
        else:
            kw = {"json": body} if body is not None else {}
            getattr(client, verb)(f"/s/{TOKEN}{road}", headers=headers, **kw)
        assert door in asked, (path, asked)


def _filled(path: str, row: dict) -> str:
    """``path`` with its parameters filled for ``row``."""
    import re as _re

    def one(m):
        name = m.group(1).split(":", 1)[0]
        return {"app_id": row["id"], "id": row["id"], "sha": row["release_sha256"], "path": "index.html"}.get(name, "x")
    return _re.sub(r"{([^}]+)}", one, path)


def _leaf_routes(routes):
    """Every route of the app, the included routers' too."""
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            yield from _leaf_routes(inner.routes)
        else:
            yield r


# Every route under ``/v1/apps/{app_id}``, each named on purpose: a new route
# fails the walk below until it is added here, refused or named.
APP_ROUTES = frozenset({
    "DELETE /v1/apps/{app_id}",
    "DELETE /v1/apps/{app_id}/api/{path:path}",
    "DELETE /v1/apps/{app_id}/bindings/{name}/{path:path}",
    "DELETE /v1/apps/{app_id}/egress/{host}/{path:path}",
    "DELETE /v1/apps/{app_id}/follow",
    "DELETE /v1/apps/{app_id}/secrets/{name}",
    "GET /v1/apps/{app_id}",
    "GET /v1/apps/{app_id}/api/{path:path}",
    "GET /v1/apps/{app_id}/bindings/{name}/snapshot/{snap}",
    "GET /v1/apps/{app_id}/bindings/{name}/{path:path}",
    "GET /v1/apps/{app_id}/catalog/{feed}",
    "GET /v1/apps/{app_id}/client/media",
    "GET /v1/apps/{app_id}/client/{sha}/",
    "GET /v1/apps/{app_id}/client/{sha}/{path:path}",
    "GET /v1/apps/{app_id}/deploy/status",
    "GET /v1/apps/{app_id}/egress/{host}/{path:path}",
    "GET /v1/apps/{app_id}/html",
    "GET /v1/apps/{app_id}/jobs/{job_id}",
    "GET /v1/apps/{app_id}/logs",
    "GET /v1/apps/{app_id}/secrets",
    "GET /v1/apps/{app_id}/state",
    "PATCH /v1/apps/{app_id}/api/{path:path}",
    "PATCH /v1/apps/{app_id}/bindings/{name}/{path:path}",
    "PATCH /v1/apps/{app_id}/egress/{host}/{path:path}",
    "PATCH /v1/apps/{app_id}/state",
    "POST /v1/apps/{app_id}/actions/batch",
    "POST /v1/apps/{app_id}/actions/{action_id}",
    "POST /v1/apps/{app_id}/actions/{action_id}/route",
    "POST /v1/apps/{app_id}/api/{path:path}",
    "POST /v1/apps/{app_id}/approve",
    "POST /v1/apps/{app_id}/bindings/{name}/{path:path}",
    "POST /v1/apps/{app_id}/catalog/{method}",
    "POST /v1/apps/{app_id}/deploy/approve",
    "POST /v1/apps/{app_id}/deploy/reject",
    "POST /v1/apps/{app_id}/egress/{host}/{path:path}",
    "POST /v1/apps/{app_id}/events",
    "POST /v1/apps/{app_id}/follow/send",
    "POST /v1/apps/{app_id}/follow/take",
    "POST /v1/apps/{app_id}/hide",
    "POST /v1/apps/{app_id}/inbound/{name}",
    "POST /v1/apps/{app_id}/media/clear",
    "POST /v1/apps/{app_id}/platform/{method}",
    "POST /v1/apps/{app_id}/purge",
    "POST /v1/apps/{app_id}/push",
    "POST /v1/apps/{app_id}/rollback",
    "POST /v1/apps/{app_id}/unhide",
    "POST /v1/apps/{app_id}/viewer-token",
    "POST /v1/apps/{app_id}/warm",
    "PUT /v1/apps/{app_id}/api/{path:path}",
    "PUT /v1/apps/{app_id}/bindings/{name}/{path:path}",
    "PUT /v1/apps/{app_id}/egress/{host}/{path:path}",
    "PUT /v1/apps/{app_id}/secrets/{name}",
    "WS /v1/apps/{app_id}/ws",
    "WS /v1/apps/{app_id}/ws/{path:path}",
})


def test_a_link_s_claim_opens_no_route_of_the_app_itself(upstream):
    """Every route under ``/v1/apps/{app_id}``, presented a link's claim and
    nothing else: each refuses, but those named here as reaching no app data,
    and the app's server is never called. A route added under the prefix
    fails until it refuses or is named."""
    no_app_data = {
        "GET /v1/apps/{app_id}/client/{sha}/{path:path}": "a release's files, served by its hash to whoever holds it",
        "GET /v1/apps/{app_id}/client/media": "a media address, which carries its own short token",
        "POST /v1/apps/{app_id}/inbound/{name}": "a vendor's hook, which carries the vendor's own secret",
    }
    from starlette.routing import WebSocketRoute
    from starlette.websockets import WebSocketDisconnect
    row = _folder_app(LISTED_APP)
    _install(row, upstream.server_port)
    _link(row)
    claim = _claim()
    token = claim["Authorization"].split(" ", 1)[1]
    app.dependency_overrides.pop(get_current_user, None)
    client.cookies.clear()
    answers: dict[str, int] = {}
    for route in _leaf_routes(app.routes):
        path = getattr(route, "path", "")
        if not path.startswith("/v1/apps/{"):
            continue
        url = _filled(path, row)
        if isinstance(route, WebSocketRoute):
            try:
                with client.websocket_connect(url) as ws:
                    ws.send_text(json.dumps({"type": "auth", "token": token}))
                    msg = ws.receive()
                    answers[f"WS {path}"] = int(msg.get("code") or 0)
            except WebSocketDisconnect as e:
                answers[f"WS {path}"] = e.code
            continue
        for method in sorted((route.methods or set()) - {"HEAD", "OPTIONS"}):
            r = client.request(method, url, headers={**claim, "Origin": "http://testserver"},
                               json={"sig": "x", "calls": [], "args": {}})
            answers[f"{method} {path}"] = r.status_code
    # The claim is what each route refuses (401, 403, 404, the socket's 4401),
    # never the request's own fields (400, 422).
    opened = {k: v for k, v in answers.items() if v not in (401, 403, 404, 4401) and k not in no_app_data}
    assert opened == {}, opened
    assert set(answers) == APP_ROUTES, set(answers) ^ APP_ROUTES
    assert set(no_app_data) <= set(answers)
    assert _Upstream.hits == []


def test_an_outside_caller_reaches_an_app_only_through_the_method_road():
    from auth import external_endpoints
    app_routes = [p.pattern for p, _m in external_endpoints._ALLOWLIST if "/v1/apps" in p.pattern]
    assert app_routes == [], app_routes
    assert external_endpoints._APP_METHOD.pattern.endswith("/api/[a-z0-9][a-z0-9-]{0,63}$")
    assert "outside_reach.admit" in inspect.getsource(app_outside.check_outside_method)
    assert "check_outside_method" in inspect.getsource(app_proxy.proxy_api)


def test_a_caller_meets_an_app_that_opens_nothing_with_the_404():
    from fastapi import HTTPException
    book = {"exports": {"methods": {"book": {"description": "Book", "min_role": "external"}}}}
    listed = _folder_app({**book, "external": {"reach": {}}}, slug="listed")
    asyncio.run(app_outside.check_outside_method(listed, "book"))
    listless = _folder_app(book, slug="listless")
    with pytest.raises(HTTPException) as e:
        asyncio.run(app_outside.check_outside_method(listless, "book"))
    assert e.value.status_code == 404

# ── the folders an app reads ────────────────────────────────────────────────


def test_a_listed_app_that_reads_a_workspace_folder_serves_its_link(upstream):
    """The folders an app reads close none of its roads: its list does."""
    row = _folder_app({**LISTED_APP, "files": {"read": ["workspace/films"]}}, slug="studio")
    _install(row, upstream.server_port)
    _link(row)
    assert external.load_live_link(TOKEN) is not None
    assert client.get(f"/s/{TOKEN}").status_code == 200
    assert client.get(f"/s/{TOKEN}/api/slots", headers=_claim()).status_code == 200


# ── what a release must carry ───────────────────────────────────────────────


def _client_only(slug: str, manifest: dict) -> Path:
    src = config.AGENTS_DIR / AGENT / "workspace" / "apps" / slug
    for rel, text in {"app.json": json.dumps(manifest), "client/index.html": "<p>hi</p>"}.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return src


def test_a_release_with_no_list_is_refused_while_a_link_lives():
    src = _client_only("site", {"title": "Site"})
    first = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "site", src, "workspace/apps/site", cold=True))
    row = task_store.get_app(first["app_id"])
    before = task_store.get_app(row["id"])
    _link(row)
    (src / "app.json").write_text(json.dumps({"title": "Site again"}))
    with pytest.raises(app_deploy.DeployError, match="must say what visitors reach"):
        asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "site", src, "workspace/apps/site", cold=True))
    after = task_store.get_app(row["id"])
    assert after["title"] == before["title"] and after["release_sha256"] == before["release_sha256"]
    # With a list the release goes through.
    (src / "app.json").write_text(json.dumps({"title": "Site", "external": {"reach": {}}}))
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "site", src, "workspace/apps/site", cold=True))
    assert out["status"] in ("ok", "pending approval"), out


def test_a_pick_alone_asks_for_a_list_and_neither_asks_nothing():
    from storage.agents import outside_store
    row = _folder_app({}, slug="caller")
    assert outside_reach.release_refusal(row, {}, {}) == ""
    outside_store.update(AGENT, add_apps=[{"app_id": row["id"], "methods": []}])
    assert outside_reach.release_refusal(row, {}, {}) == outside_reach.PICK_NEEDS_LIST
    assert outside_reach.release_refusal(row, {"reach": {}}, {}) == ""
    assert outside_reach.release_refusal(None, {}, {}) == ""


def test_a_rollback_to_a_release_with_no_list_is_refused():
    src = _client_only("roll", {"title": "Roll"})
    asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "roll", src, "workspace/apps/roll", cold=True))
    (src / "app.json").write_text(json.dumps({"title": "Roll", "external": {"reach": {}}}))
    out = asyncio.run(app_deploy.deploy_folder(AGENT, "", None, "roll", src, "workspace/apps/roll", cold=True))
    row = task_store.get_app(out["app_id"])
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(row, OWNER))
        row = task_store.get_app(row["id"])
    _link(row)
    stopped: list[str] = []

    async def _stop(app_id, name):
        stopped.append(app_id)

    import unittest.mock as um
    with um.patch.object(app_supervisor, "stop", _stop), \
            pytest.raises(app_deploy.DeployError, match="cannot come back"):
        asyncio.run(app_deploy.rollback_folder(row, by_person=True))
    assert stopped == [], "refused before the server is stopped"


def test_an_approval_that_drops_a_list_while_a_link_lives_is_refused():
    row = _folder_app(LISTED_APP)
    waiting = app_deploy.validate_app_json({}, AGENT, shared=True)
    row = task_store.upsert_app(AGENT, "", None, "board", blocks=waiting.blocks(), actions_json=waiting.actions_json)
    assert outside_reach.approval_problem(row) == ""
    _link(row)
    assert outside_reach.approval_problem(row) == outside_reach.LIST_TAKEN_AWAY
    # A 2.0 release waiting on an app that never had a list is approved as before.
    listless = _folder_app({}, slug="old")
    _link(listless, token=TOKEN + "x")
    assert outside_reach.approval_problem(listless) == ""


def test_a_template_import_with_no_list_is_refused_before_the_folder_is_written(tmp_path):
    from services.apps import app_blueprints
    row = _folder_app({}, slug="tpl")
    _link(row)
    working = config.AGENTS_DIR / AGENT / row["rel_path"] / "app.json"
    kept = working.read_text()
    bundle = tmp_path / "bundle"
    _write(bundle, {"title": "Tpl again"})
    with pytest.raises(app_blueprints.BlueprintError, match="must say what visitors reach"):
        asyncio.run(app_blueprints.import_folder(AGENT, "", None, "tpl", bundle, template_slug="tpl",
                                                 tasks=None))
    assert working.read_text() == kept


# ── a manager's step ────────────────────────────────────────────────────────

EDITOR = "reach-editor"
MANAGER_RELEASE = ("A manager of this agent approves each release of this app. This app can show files from your "
                   "workspace or knowledge to people outside OtoDock.")
FILMS = {"title": "Studio", "external": {"reach": {}}, "files": {"read": ["workspace/films"]}}


def _editor() -> UserContext:
    return UserContext(sub=EDITOR, email=f"{EDITOR}@test.com", name=EDITOR, role="member", agents=[AGENT],
                       agent_roles={AGENT: "editor"})


@pytest.fixture
def people(monkeypatch):
    """An editor beside the manager, the managers' notices caught, and the
    link route's confirm passed."""
    from unittest.mock import AsyncMock
    task_store.upsert_user(EDITOR, f"{EDITOR}@test.com", "Editor", "member")
    task_store.add_user_agent(EDITOR, AGENT, "editor", "test")
    (config.AGENTS_DIR / AGENT / "workspace" / "films").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("auth.confirm.confirm_human", AsyncMock())
    told: list[dict] = []
    monkeypatch.setattr("services.notifications.notification_manager.fire_from_thread",
                        lambda **kw: told.append(kw))
    return told


def _deploy(slug: str, src: Path, **kw) -> dict:
    return asyncio.run(app_deploy.deploy_folder(AGENT, "", None, slug, src, f"workspace/apps/{slug}", cold=True,
                                                **kw))


def _live(slug: str, manifest: dict) -> tuple[dict, Path]:
    """A folder app deployed and approved by the manager, its working folder."""
    src = _client_only(slug, manifest)
    out = _deploy(slug, src)
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(task_store.get_app(out["app_id"]), OWNER))
    return task_store.get_app(out["app_id"]), src


def test_every_release_of_an_app_that_shows_outside_people_a_folder_waits_for_a_manager(people, monkeypatch):
    """The program decides what a listed route sends, so a release of the
    program alone waits too, whatever the app's switch says."""
    from unittest.mock import AsyncMock
    pending = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", pending)
    row, src = _live("studio", FILMS)
    assert not row.get("deploy_requires_approval")
    # Open to nobody outside: the app's own business.
    (src / "client" / "index.html").write_text("<p>one</p>")
    assert _deploy("studio", src)["status"] == "ok"
    _link(task_store.get_app(row["id"]))
    (src / "client" / "index.html").write_text("<p>two</p>")
    pending.reset_mock()
    out = _deploy("studio", src)
    assert out["status"] == "pending approval" and out["manager_approves"] is True, out
    # The managers are told it waits, never the editors.
    assert [c.kwargs["target"] for c in pending.await_args_list] == [OWNER]
    assert pending.await_args.args[1] == f"{outside_reach.MANAGER_WAITS} Open the app to approve or reject it."
    # The agent reads who approves.
    import sys

    from tests._paths import CUSTOM_MCPS
    if str(CUSTOM_MCPS / "display-mcp") not in sys.path:
        sys.path.insert(0, str(CUSTOM_MCPS / "display-mcp"))
    import app_tools
    said = app_tools._deploy_reply("studio", out, "deploy again")[0].text
    assert ("because it can show files from your workspace or knowledge to people outside OtoDock, so a manager"
            in said)
    before = task_store.get_app(row["id"])["release_sha256"]
    with pytest.raises(app_deploy.DeployError) as e:
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), EDITOR))
    assert str(e.value) == MANAGER_RELEASE
    assert task_store.get_app(row["id"])["release_sha256"] == before
    asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    assert task_store.get_app(row["id"])["release_sha256"] != before
    # An admin stands for a manager. The same change of an app that reads
    # no workspace folder goes live.
    task_store.upsert_user("reach-admin", "reach-admin@test.com", "Admin", "admin")
    assert outside_reach.is_manager("reach-admin", row) and not outside_reach.is_manager(EDITOR, row)
    plain, plain_src = _live("plain", {"title": "Plain", "external": {"reach": {}}})
    _link(plain, token=TOKEN + "p")
    (plain_src / "client" / "index.html").write_text("<p>two</p>")
    assert _deploy("plain", plain_src)["status"] == "ok"


def test_the_release_that_first_opens_a_folder_tells_the_managers_once(people):
    row, src = _live("studio", {"title": "Studio", "external": {"reach": {}}})
    _link(row)
    (src / "app.json").write_text(json.dumps(FILMS))
    assert _deploy("studio", src)["manager_approves"] is True
    with pytest.raises(app_deploy.DeployError, match="A manager of this agent approves"):
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), EDITOR))
    assert people == []
    asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    assert [t["title"] for t in people] == ["Studio is now open to people outside OtoDock"]
    notice = people[0]
    assert notice["audience"] == "manager" and notice["target"] == AGENT
    assert notice["body"] == "It can show them files from workspace/films. A manager approves each release."
    # Open already: the next release waits for a manager again, and tells nobody.
    (src / "client" / "index.html").write_text("<p>again</p>")
    assert _deploy("studio", src)["manager_approves"] is True
    with pytest.raises(app_deploy.DeployError, match="A manager of this agent approves"):
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), EDITOR))
    asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    assert len(people) == 1


def test_a_release_that_turns_approval_off_is_told_to_the_managers_alone(people, monkeypatch):
    """The notice asks who may approve it: an editor's approval would be refused."""
    from unittest.mock import AsyncMock
    told = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", told)
    row, src = _live("signup", {"title": "Signup", "deploy_requires_approval": True})
    told.reset_mock()
    (src / "app.json").write_text(json.dumps({"title": "Signup", "deploy_requires_approval": False}))
    out = _deploy("signup", src)
    assert out["status"] == "pending approval" and out["lowers_approval"] is True, out
    assert [c.kwargs["target"] for c in told.await_args_list] == [OWNER]
    assert told.await_args.args[1].startswith("This release turns off approval for every deploy")
    assert outside_reach.approver_role(needs=False, lowers=True) == "manager"
    assert outside_reach.approver_role(needs=False, lowers=False) == "editor"


def test_a_replacing_release_that_newly_turns_approval_off_tells_the_managers(people, monkeypatch):
    """A release waits with the switch on, and the deploy that replaces it turns
    the switch off: the managers did not hear of a release that needs them."""
    from unittest.mock import AsyncMock
    told = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", told)
    row, src = _live("swap", {"title": "Swap", "deploy_requires_approval": True})
    (src / "client" / "index.html").write_text("<p>two</p>")
    told.reset_mock()
    assert _deploy("swap", src)["status"] == "pending approval"
    first = len(told.await_args_list)
    (src / "app.json").write_text(json.dumps({"title": "Swap", "deploy_requires_approval": False}))
    out = _deploy("swap", src)
    assert out["status"] == "pending approval" and out["superseded"] and out["lowers_approval"] is True, out
    assert len(told.await_args_list) == first + 1
    assert told.await_args.args[1].startswith("This release turns off approval for every deploy")
    told.reset_mock()
    (src / "client" / "index.html").write_text("<p>three</p>")
    assert _deploy("swap", src)["status"] == "pending approval"
    assert told.await_args_list == [], "a later replacement that still turns it off tells nobody anew"


def test_a_release_nobody_on_the_agent_may_approve_is_told_to_the_admins(people, monkeypatch):
    """No manager holds the agent: the notice goes to every admin, never to nobody."""
    from unittest.mock import AsyncMock

    from services.apps import audience
    from storage.identity import db_users
    told = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", told)
    monkeypatch.setattr(db_users, "get_agent_users",
                        lambda agent: [{"sub": "only-editor", "agent_role": "editor"}])
    row = _folder_app(LISTED_APP, slug="nomanager")
    asyncio.run(audience._notify_pending(row, 2, lowers=True))
    assert [c.kwargs.get("scope") for c in told.await_args_list] == ["admin"]
    told.reset_mock()
    asyncio.run(audience._notify_pending(row, 2, keys_reason=releases.SECRETS_PROGRAM))
    assert [c.kwargs.get("scope") for c in told.await_args_list] == ["admin"]
    told.reset_mock()
    asyncio.run(audience._notify_pending(row, 3))
    assert [(c.kwargs.get("scope"), c.kwargs.get("target")) for c in told.await_args_list] == [("user", "only-editor")]


@pytest.mark.parametrize("reason", ["lowers", "keys"])
def test_turning_an_app_s_approval_off_is_a_manager_s_an_admin_s_or_a_personal_owner_s(people, reason):
    """So is a release that brings the app's secrets to a changed program."""
    why = {reason: True}
    assert outside_reach.approver_role(needs=False, **{"lowers": False, **why}) == "manager"
    shared = _folder_app(LISTED_APP, slug="plain")
    assert outside_reach.manager_refusal(shared, EDITOR) == ""
    assert outside_reach.manager_refusal(shared, EDITOR, **why) == outside_reach.LOWERS_MANAGER
    assert outside_reach.manager_refusal(shared, "", **why) == outside_reach.LOWERS_MANAGER
    assert outside_reach.manager_refusal(shared, OWNER, **why) == ""
    admin = UserContext(sub="reach-admin", email="a@test.com", name="Admin", role="admin", agents=[],
                        agent_roles={})
    assert outside_reach.manager_refusal(shared, admin, **why) == ""
    personal = {**shared, "username": "editor", "owner_sub": EDITOR}
    assert outside_reach.manager_refusal(personal, EDITOR, **why) == ""
    assert outside_reach.manager_refusal(personal, "someone-else", **why) == outside_reach.LOWERS_OWNER


@pytest.mark.parametrize("adds", ["reach.media", "media.put"])
def test_a_release_that_adds_media_to_an_app_the_rule_names_waits_for_a_manager(people, adds):
    row, src = _live("studio", FILMS)
    _link(row)
    manifest = json.loads(json.dumps(FILMS))
    if adds == "reach.media":
        manifest["external"]["reach"]["media"] = True
    else:
        manifest["actions"] = [{"id": "put", "label": "Add a film", "type": "platform", "method": "media.put"}]
    (src / "app.json").write_text(json.dumps(manifest))
    out = _deploy("studio", src)
    assert out["status"] == "pending approval" and out["manager_approves"] is True, out
    pending = task_store.get_app(row["id"])
    assert outside_reach.manager_refusal(pending, EDITOR) == MANAGER_RELEASE
    assert outside_reach.manager_refusal(pending, OWNER) == ""


def test_the_card_names_the_folders_of_the_app_s_copies_and_who_may_remove_them(people):
    from services.apps import app_media_store
    row, _src = _live("studio", {"title": "Studio", "external": {"reach": {}}})
    assert "media_from" not in outside_reach.card_external(row, _editor())[0]
    _copy_in(row)
    ext = outside_reach.card_external(row, _editor())[0]
    assert (ext["media_from"], ext["media_damaged"], ext["may_clear_media"]) == (["workspace/films"], False, False)
    assert (ext["media_count"], ext["media_size"]) == (1, len(CLIP))
    # One card read opens the record once.
    real, reads = app_media_store.read_index, []
    with pytest.MonkeyPatch.context() as m:
        m.setattr(app_media_store, "read_index", lambda r: (reads.append(1), real(r))[1])
        assert outside_reach.card_external(row, _user())[0]["may_clear_media"] is True
    assert len(reads) == 1
    (app_media_store.media_dir(row) / app_media_store.INDEX_NAME).write_text("{not json")
    ext = outside_reach.card_external(row, _user())[0]
    assert (ext["media_from"], ext["media_damaged"]) == ([], True)


def test_a_release_that_waits_for_its_media_alone_says_so(people):
    row, _src = _live("studio", {"title": "Studio", "external": {"reach": {}}})
    _copy_in(row)
    assert outside_reach.manager_waits(row) == outside_reach.MANAGER_WAITS_MEDIA
    films, _src = _live("films", FILMS)
    assert outside_reach.manager_waits(films) == outside_reach.MANAGER_WAITS


def test_a_copy_keeps_its_app_under_the_manager_rule_until_a_person_removes_it(people):
    from services.apps import app_media_store
    row, _src = _live("studio", {"title": "Studio", "external": {"reach": {}}})
    _link(row)
    assert not outside_reach.needs_manager(row)
    copy = _copy_in(row)
    assert outside_reach.needs_manager(row)
    assert outside_reach.manager_refusal(row, EDITOR, outside_reach.LINK) == (
        "A manager of this agent makes the links of this app. This app can show files from your workspace "
        "or knowledge to people outside OtoDock.")
    assert outside_reach.manager_refusal(row, OWNER, outside_reach.LINK) == ""
    app_media_store.remove(row, copy["name"], by="u1")
    assert not outside_reach.needs_manager(row)
    # A record that cannot be read counts as a folder no pick opens, never as none.
    _copy_in(row)
    (app_media_store.media_dir(row) / app_media_store.INDEX_NAME).write_text("{not json")
    assert outside_reach.needs_manager(row)
    assert outside_reach._reads_workspace(row) == (app_media_store.UNKNOWN_SOURCE,)


def test_a_new_pin_of_the_slug_finds_the_copies_and_the_rule_still_counts_them(people):
    from services.apps import app_media_store
    row, _src = _live("studio", {"title": "Studio", "external": {"reach": {}}})
    _copy_in(row)
    task_store.delete_app(row["id"])
    again = task_store.upsert_app(AGENT, "", None, "studio", title="Studio", rel_path="workspace/apps/studio",
                                  kind="folder")
    assert again["id"] != row["id"] and app_media_store.sources(again) == ("workspace/films",)
    assert outside_reach._reads_workspace(again) == ("workspace/films",)


def test_a_personal_app_with_a_copy_takes_no_link():
    row = task_store.upsert_app(AGENT, "owner", OWNER, "notes", title="Notes", rel_path="workspace/apps/notes",
                                kind="folder")
    _copy_in(row, "users/owner/workspace/notes")
    assert outside_reach.manager_refusal(row, OWNER, outside_reach.LINK) == outside_reach.PERSONAL_NO_LINK


def test_the_opening_notice_names_every_folder(people):
    (config.AGENTS_DIR / AGENT / "workspace" / "photos").mkdir(parents=True, exist_ok=True)
    row, _src = _live("studio", {**FILMS, "files": {"read": ["workspace/films", "workspace/photos"]}})
    assert outside_reach.link_opens(row) == ("workspace/films", "workspace/photos")
    assert client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"],
                                           "scope": "external"}).status_code == 200
    assert [t["body"] for t in people] == [
        "It can show them files from workspace/films and workspace/photos. A manager approves each release."]


def test_a_release_that_drops_the_folder_tells_nobody_it_opened_one(people):
    """A 2.0 app that read a workspace folder and had no list, with its
    link: the release that adds the list and drops the folder waits for a
    manager (what serves still reads the folder), and its approval opens no
    folder, so nobody is told one opened."""
    row, src = _live("studio", {"title": "Studio", "files": {"read": ["workspace/films"]}})
    _link(row)
    (src / "app.json").write_text(json.dumps({"title": "Studio", "external": {"reach": {}}}))
    assert _deploy("studio", src)["manager_approves"] is True
    pending = task_store.get_app(row["id"])
    assert outside_reach.opening(pending) == ()
    asyncio.run(app_deploy.approve_pending(pending, OWNER))
    assert people == []
    assert not outside_reach.needs_manager(task_store.get_app(row["id"]))


def test_a_consent_that_approves_a_rolled_back_release_clears_its_number_when_nothing_goes_live(monkeypatch):
    """The template consent's own call of ``approved_again``: the release
    that serves after the roll back answers again and its number leaves the
    record, though the release the consent came with waits (it brings a
    server)."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification",
                        AsyncMock(return_value=[]))
    row, src = _live("site", WIDE)
    (src / "app.json").write_text(json.dumps(NARROW))
    out = _deploy("site", src)
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    asyncio.run(app_deploy.rollback_folder(task_store.get_app(row["id"]), by_person=True, by_sub=OWNER))
    back = task_store.get_app(row["id"])
    assert outside_reach.serving(back).state == ROLLED_BACK and releases.rolled_back(back) == {1}
    (src / "app.json").write_text(json.dumps(WIDE))
    (src / "server").mkdir(exist_ok=True)
    (src / "server" / "index.ts").write_text("export {}")
    out = _deploy("site", src, approve_as=OWNER)
    assert out["status"] == "pending approval" and out.get("adds_server"), out
    after = task_store.get_app(row["id"])
    assert releases.current_number(after) == 1 and releases.rolled_back(after) == frozenset()
    assert outside_reach.serving(after).routes == ("/a", "/b")


def test_a_record_of_a_roll_back_that_cannot_be_read_shuts_the_app_with_its_own_words(people, monkeypatch):
    from api.sharing import shares
    row, _src = _two_releases(monkeypatch)
    (releases.app_release_dir(row) / releases.ROLLED_BACK_NAME).write_text("not a number")
    outside_reach.forget(row["id"])
    assert outside_reach.serving(row).state == outside_reach.RECORD
    assert outside_reach.shut_by(row) == outside_reach.RECORD and external.load_live_link(TOKEN) is None
    r = client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"], "scope": "external"})
    assert r.status_code == 400 and r.json()["detail"] == shares.RECORD_FOR_A_LINK
    assert outside_reach.card_external(row, _user())[0]["outside_shut"] == outside_reach.RECORD
    # The next release that goes live clears it.
    outside_reach.went_live(row)
    assert outside_reach.serving(task_store.get_app(row["id"])).state == LISTED


def test_the_client_road_of_an_app_that_opens_nothing_refuses_whatever_the_hash():
    row = _folder_app({"title": "Plain"}, slug="plain")
    sha = row["release_sha256"]
    assert outside_reach.serving(row).state == NOLIST
    assert outside_reach.admit(row, outside_reach.CLIENT, sha) == outside_reach.NOT_OPEN
    listed = _folder_app(LISTED_APP, slug="listed")
    assert outside_reach.admit(listed, outside_reach.CLIENT, listed["release_sha256"]) == ""
    assert outside_reach.admit(listed, outside_reach.CLIENT, sha) == outside_reach.NOT_OPEN


def test_a_template_s_consent_never_stands_for_a_manager(people):
    row, src = _live("studio", FILMS)
    _link(row)
    (config.AGENTS_DIR / AGENT / "workspace" / "notes").mkdir()
    (src / "app.json").write_text(json.dumps({**FILMS, "files": {"read": ["workspace/films", "workspace/notes"]}}))
    out = _deploy("studio", src, approve_as=OWNER)
    assert out["status"] == "pending approval" and out["consent_refused"] == MANAGER_RELEASE, out
    assert not task_store.app_actions_approved(task_store.get_app(row["id"]))


def test_a_roll_back_of_such_an_app_is_a_manager_s(people):
    row, src = _live("studio", FILMS)
    (src / "client" / "index.html").write_text("<p>two</p>")
    _deploy("studio", src)
    _link(task_store.get_app(row["id"]))
    row = task_store.get_app(row["id"])
    with pytest.raises(app_deploy.DeployError, match="A manager of this agent rolls this app back"):
        asyncio.run(app_deploy.rollback_folder(row, by_person=False))
    with pytest.raises(app_deploy.DeployError, match="A manager of this agent rolls this app back"):
        asyncio.run(app_deploy.rollback_folder(row, by_person=True, by_sub=EDITOR))
    assert asyncio.run(app_deploy.rollback_folder(row, by_person=True, by_sub=OWNER))["release"] == 1


def test_what_the_rule_reads_cannot_be_dodged(people):
    """A waiting release that drops the folder, a reject that brings it back
    and a link that sleeps change nothing."""
    row, src = _live("studio", FILMS)
    share = _link(row)
    (src / "app.json").write_text(json.dumps({"title": "Studio", "external": {"reach": {}}}))
    out = _deploy("studio", src)
    assert out["manager_approves"] is True, "the serving release still reads the folder"
    asyncio.run(app_deploy.reject_pending(task_store.get_app(row["id"])))
    assert outside_reach.needs_manager(task_store.get_app(row["id"]))
    share_store.set_share_expiry(share["id"], "2026-01-01T00:00:00+00:00")
    assert not share_store.live_app_links(row["id"])
    assert outside_reach.needs_manager(task_store.get_app(row["id"])), "a link that sleeps can wake"
    share_store.revoke_share(share["id"])
    assert not outside_reach.needs_manager(task_store.get_app(row["id"]))
    # A knowledge folder the card added is the card's, not a manager's.
    from storage.agents import outside_store
    knows = {"title": "Faq", "external": {"reach": {}}, "files": {"read": ["knowledge/faq"]}}
    (config.AGENTS_DIR / AGENT / "knowledge" / "faq").mkdir(parents=True, exist_ok=True)
    faq, _src = _live("faq", knows)
    _link(faq, token=TOKEN + "f")
    assert outside_reach.needs_manager(faq)
    outside_store.update(AGENT, add_knowledge=["faq"])
    assert not outside_reach.needs_manager(faq)


def test_a_link_to_an_app_that_reads_a_workspace_folder_is_a_manager_s(people):
    row, _src = _live("studio", FILMS)
    body = {"target_kind": "app", "target_id": row["id"], "scope": "external"}
    app.dependency_overrides[get_current_user] = _editor
    r = client.post("/v1/shares", json=body)
    assert r.status_code == 403 and r.json()["detail"] == (
        "A manager of this agent makes the links of this app. This app can show files from your workspace or "
        "knowledge to people outside OtoDock."), r.text
    assert not share_store.list_target_shares("app", row["id"])
    app.dependency_overrides[get_current_user] = _user
    assert client.post("/v1/shares", json=body).status_code == 200
    assert [t["title"] for t in people] == ["Studio is now open to people outside OtoDock"]
    # A second link opens nothing new.
    assert client.post("/v1/shares", json=body).status_code == 200
    assert len(people) == 1


def test_a_waiting_release_replaced_by_one_for_a_manager_tells_the_managers(people, monkeypatch):
    from unittest.mock import AsyncMock
    told = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", told)
    row, src = _live("studio", {"title": "Studio", "external": {"reach": {}}})
    _link(row)
    (src / "app.json").write_text(json.dumps({"title": "Studio", "external": {"reach": {"state": ["a"]}}}))
    told.reset_mock()
    assert _deploy("studio", src)["status"] == "pending approval"
    assert sorted(c.kwargs["target"] for c in told.await_args_list) == sorted([OWNER, EDITOR])
    # It is replaced by a release that reads a workspace folder: the managers are told.
    told.reset_mock()
    (src / "app.json").write_text(json.dumps({**FILMS, "external": {"reach": {"state": ["a"]}}}))
    assert _deploy("studio", src)["manager_approves"] is True
    assert [c.kwargs["target"] for c in told.await_args_list] == [OWNER]
    # Replaced again while it waits for a manager: nothing new to say.
    told.reset_mock()
    (src / "client" / "index.html").write_text("<p>again</p>")
    assert _deploy("studio", src)["manager_approves"] is True
    told.assert_not_called()


def test_bringing_back_a_link_of_such_an_app_is_a_manager_s(people):
    """A link that ended, or one paused, serves again, for longer or with
    its buttons only by a manager's change. A revoke stays anyone's who may
    share the app."""
    row, _src = _live("studio", FILMS)
    ended = share_store.create_external_share(
        target_kind="app", target_id=row["id"], created_by=OWNER, token_hash=external.token_hash("ended-link"),
        public=True, expires_at="2026-01-01T00:00:00+00:00")
    paused = _link(row)
    share_store.set_share_state(paused["id"], "suspended")
    words = ("A manager of this agent makes the links of this app. This app can show files from your workspace "
             "or knowledge to people outside OtoDock.")
    app.dependency_overrides[get_current_user] = _editor
    for share, change in ((ended, {"expires_in": "7d"}), (paused, {"resume": True}),
                          (paused, {"allow_actions": True})):
        r = client.patch(f"/v1/shares/{share['id']}", json=change)
        assert r.status_code == 403 and r.json()["detail"] == words, (change, r.text)
    assert not share_store.live_app_links(row["id"])
    app.dependency_overrides[get_current_user] = _user
    assert client.patch(f"/v1/shares/{ended['id']}", json={"expires_in": "7d"}).status_code == 200
    assert [s["id"] for s in share_store.live_app_links(row["id"])] == [ended["id"]]
    app.dependency_overrides[get_current_user] = _editor
    assert client.patch(f"/v1/shares/{paused['id']}", json={"revoke": True}).status_code == 200
    app.dependency_overrides[get_current_user] = _user


def test_a_personal_app_that_reads_its_owner_s_folders_takes_no_link():
    row = task_store.upsert_app(AGENT, "owner", OWNER, "notes", title="Notes",
                                rel_path="users/owner/workspace/apps/notes", kind="folder")
    src = config.AGENTS_DIR / AGENT / row["rel_path"]
    _write(src, {"external": {"reach": {}}, "files": {"read": ["workspace/notes"]}})
    rel, sha, _n = releases.cut_folder_release(row, src)
    row = task_store.set_app_release(row["id"], rel, sha)
    assert outside_reach.manager_refusal(row, OWNER, outside_reach.LINK) == outside_reach.PERSONAL_NO_LINK
    # One with a link takes no release that names a folder, and any other.
    plain = task_store.upsert_app(AGENT, "owner", OWNER, "page", title="Page",
                                  rel_path="users/owner/workspace/apps/page", kind="folder")
    _link(plain)
    refused = outside_reach.release_refusal(plain, {"reach": {}}, {"read": ["workspace/notes"]})
    assert refused == f"{outside_reach.PERSONAL_NO_LINK} Stop the link first."
    assert outside_reach.release_refusal(plain, {"reach": {}}, {}) == ""


def test_the_plain_approve_of_such_an_app_is_a_manager_s(people):
    """A manifest a roll back put back waits on the plain card: an editor's
    click is refused with the sentence, a manager's goes through."""
    row, _src = _live("studio", FILMS)
    _link(row)
    waiting = app_deploy.validate_app_json({**FILMS, "title": "Studio"}, AGENT, shared=True)
    row = task_store.upsert_app(AGENT, "", None, "studio", blocks={**waiting.blocks(), "egress": '["example.com"]'})
    assert not task_store.app_actions_approved(row)
    body = {"sig": task_store.manifest_sig(row)}
    app.dependency_overrides[get_current_user] = _editor
    r = client.post(f"/v1/apps/{row['id']}/approve", json=body)
    assert r.status_code == 409 and r.json()["detail"] == MANAGER_RELEASE, r.text
    app.dependency_overrides[get_current_user] = _user
    assert client.post(f"/v1/apps/{row['id']}/approve", json=body).status_code == 200


def test_the_card_says_a_manager_approves_and_an_editor_cannot(people):
    from api.apps import apps as apps_api
    row, _src = _live("studio", FILMS)
    _link(row)
    row = task_store.get_app(row["id"])
    editor, = apps_api.shape_app_rows([row], _editor())
    manager, = apps_api.shape_app_rows([row], _user())
    assert editor["external"]["manager_approves"] is True and editor["can_approve"] is False
    assert manager["external"]["manager_approves"] is True and manager["can_approve"] is True
    # Whether a new link may open the app is the release that serves, never a waiting manifest.
    assert manager["external"]["outside_open"] is True
    waiting = app_deploy.validate_app_json({"title": "Studio"}, AGENT, shared=True)
    row = task_store.upsert_app(AGENT, "", None, "studio", blocks=waiting.blocks(), actions_json=waiting.actions_json)
    shaped, = apps_api.shape_app_rows([row], _user())
    assert shaped["external"]["reach"] is None and shaped["external"]["outside_open"] is True
    listless = _folder_app({"title": "Old"}, slug="old")
    waits_with_list = app_deploy.validate_app_json(FILMS, AGENT, shared=True)
    listless = task_store.upsert_app(AGENT, "", None, "old", blocks=waits_with_list.blocks(),
                                     actions_json=waits_with_list.actions_json)
    shaped, = apps_api.shape_app_rows([listless], _user())
    assert shaped["external"]["reach"] == {"routes": [], "state": [], "media": False}
    assert shaped["external"]["outside_open"] is False


# ── the approved list and the copy that serves ─────────────────────────────


def test_a_list_changed_at_rest_in_the_live_release_opens_nothing():
    row = _folder_app(LISTED_APP)
    _link(row)
    assert outside_reach.serving(row).state == LISTED
    live = releases.live_release_dir(row)
    (live / "app.json").write_text(json.dumps({"external": {"reach": {"routes": ["/slots", "/owner"]}}}))
    outside_reach.forget(row["id"])
    assert outside_reach.serving(row).state == CLOSED
    assert external.load_live_link(TOKEN) is None


def _cut_from(monkeypatch, manifest: dict) -> None:
    """The release copy is cut from another read of app.json than the one
    the deploy validated: ``manifest`` while the copy is made."""
    real = releases.cut_folder_release

    def _cut(row_, source, **kw):
        kept = (source / "app.json").read_text()
        (source / "app.json").write_text(json.dumps(manifest))
        try:
            return real(row_, source, **kw)
        finally:
            (source / "app.json").write_text(kept)

    monkeypatch.setattr(releases, "cut_folder_release", _cut)


def test_a_release_goes_live_only_with_the_manifest_a_person_approved(monkeypatch):
    narrow = {"title": "Site", "external": {"reach": {"routes": ["/a"]}}}
    row, src = _live("site", narrow)
    before = task_store.get_app(row["id"])
    # The manifest on the row is the approved one: the copy carries a wider list.
    _cut_from(monkeypatch, {"title": "Site", "external": {"reach": {"routes": ["/a", "/b"]}}})
    (src / "client" / "index.html").write_text("<p>two</p>")
    with pytest.raises(app_deploy.DeployError) as e:
        _deploy("site", src)
    assert str(e.value) == outside_reach.COPY_CHANGED
    after = task_store.get_app(row["id"])
    assert after["release_sha256"] == before["release_sha256"] and not after["pending_release"]
    assert task_store.app_actions_approved(after) and outside_reach.serving(after).routes == ("/a",)
    assert [d.name for d in releases.app_release_dir(after).iterdir() if d.name.isdigit()] == ["1"]
    # A changed manifest waits, and its copy is not the card's: nothing is approved.
    (src / "app.json").write_text(json.dumps({"title": "Site", "external": {"reach": {"routes": ["/a", "/c"]}}}))
    assert _deploy("site", src)["status"] == "pending approval"
    with pytest.raises(app_deploy.DeployError) as e:
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    assert str(e.value) == outside_reach.COPY_NOT_CARD
    waiting = task_store.get_app(row["id"])
    assert not task_store.app_actions_approved(waiting) and waiting["release_sha256"] == before["release_sha256"]


def test_after_a_roll_back_the_release_before_answers_once_approved_again(monkeypatch):
    from unittest.mock import AsyncMock
    told = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", told)
    wide = {"title": "Site", "external": {"reach": {"routes": ["/a", "/b"]}}}
    row, src = _live("site", wide)
    (src / "app.json").write_text(json.dumps({"title": "Site", "external": {"reach": {"routes": ["/a"]}}}))
    out = _deploy("site", src)
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    _link(task_store.get_app(row["id"]))
    told.reset_mock()
    asyncio.run(app_deploy.rollback_folder(task_store.get_app(row["id"]), by_person=False))
    back = task_store.get_app(row["id"])
    assert not task_store.app_actions_approved(back)
    assert outside_reach.serving(back).state == ROLLED_BACK and external.load_live_link(TOKEN) is None
    assert told.await_args.args[0] == "Release 1 of Site is waiting for approval"
    assert told.await_args.args[1] == ("A roll back brought this release back. Open the app to approve what it may "
                                       "do again.")
    r = client.post(f"/v1/apps/{row['id']}/approve", json={"sig": task_store.manifest_sig(back)})
    assert r.status_code == 200, r.text
    assert outside_reach.serving(task_store.get_app(row["id"])).routes == ("/a", "/b")


def test_a_roll_back_that_brings_a_folder_back_waits_for_a_manager(people, monkeypatch):
    from unittest.mock import AsyncMock
    told = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", told)
    row, src = _live("studio", {**FILMS, "external": {"reach": {"routes": ["/a"]}}})
    (src / "app.json").write_text(json.dumps({"title": "Studio", "external": {"reach": {}}}))
    out = _deploy("studio", src)
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    _link(task_store.get_app(row["id"]))
    told.reset_mock()
    asyncio.run(app_deploy.rollback_folder(task_store.get_app(row["id"]), by_person=True, by_sub=OWNER))
    back = task_store.get_app(row["id"])
    assert outside_reach.serving(back).state == ROLLED_BACK
    assert [c.kwargs["target"] for c in told.await_args_list] == [OWNER]
    assert told.await_args.args[1] == f"{outside_reach.MANAGER_WAITS} Open the app to approve it."
    body = {"sig": task_store.manifest_sig(back)}
    app.dependency_overrides[get_current_user] = _editor
    r = client.post(f"/v1/apps/{row['id']}/approve", json=body)
    assert r.status_code == 409 and r.json()["detail"] == MANAGER_RELEASE
    app.dependency_overrides[get_current_user] = _user
    assert client.post(f"/v1/apps/{row['id']}/approve", json=body).status_code == 200
    assert outside_reach.serving(task_store.get_app(row["id"])).routes == ("/a",)


# ── what shuts an app after a roll back, and nothing else ────────────────

WIDE = {"title": "Site", "external": {"reach": {"routes": ["/a", "/b"]}}}
NARROW = {"title": "Site", "external": {"reach": {"routes": ["/a"]}}}


def _two_releases(monkeypatch, second: dict = NARROW) -> tuple[dict, Path]:
    """Site live with ``second`` over ``WIDE``, both approved, a link made,
    the approvers' notices caught."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification",
                        AsyncMock(return_value=[]))
    row, src = _live("site", WIDE)
    (src / "app.json").write_text(json.dumps(second))
    (src / "client" / "index.html").write_text("<p>two</p>")
    out = _deploy("site", src)
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    _link(task_store.get_app(row["id"]))
    return task_store.get_app(row["id"]), src


def _roll_back(row: dict) -> dict:
    asyncio.run(app_deploy.rollback_folder(task_store.get_app(row["id"]), by_person=False))
    return task_store.get_app(row["id"])


def _answers(row: dict) -> tuple[str, tuple[str, ...], bool]:
    fresh = task_store.get_app(row["id"])
    found = outside_reach.serving(fresh)
    return found.state, found.routes, external.load_live_link(TOKEN) is not None


def test_a_later_deploy_that_waits_never_brings_the_release_before_back(monkeypatch):
    """After a roll back, a release that waits leaves the release before shut:
    one with a new manifest, its reject, and one with the manifest approved
    before the roll back on an app whose every release waits."""
    row, src = _two_releases(monkeypatch)
    assert _answers(_roll_back(row)) == (ROLLED_BACK, (), False)
    (src / "app.json").write_text(json.dumps({"title": "Site", "external": {"reach": {"routes": ["/c"]}}}))
    assert _deploy("site", src)["status"] == "pending approval"
    assert _answers(row) == (ROLLED_BACK, (), False)
    asyncio.run(app_deploy.reject_pending(task_store.get_app(row["id"])))
    assert _answers(row) == (ROLLED_BACK, (), False)
    task_store.set_deploy_state(row["id"], requires_approval=True)
    (src / "app.json").write_text(json.dumps(NARROW))
    assert _deploy("site", src)["status"] == "pending approval"
    held = task_store.get_app(row["id"])
    assert task_store.app_actions_approved(held) and held["pending_release"]
    assert _answers(row) == (ROLLED_BACK, (), False)
    asyncio.run(app_deploy.approve_pending(held, OWNER))
    assert _answers(row) == (LISTED, ("/a",), True)
    assert releases.rolled_back(task_store.get_app(row["id"])) == frozenset()


def test_a_deploy_in_flight_or_parked_shuts_no_link(monkeypatch):
    """The release that serves keeps answering with its own approved list
    while a changed manifest is written, copied, parked, and after a deploy
    that ended with its manifest left on the row."""
    row, src = _two_releases(monkeypatch)
    seen: list[tuple] = []
    real = releases.cut_folder_release

    def _cut(row_, source, **kw):
        seen.append(_answers(row))
        return real(row_, source, **kw)

    monkeypatch.setattr(releases, "cut_folder_release", _cut)
    (src / "app.json").write_text(json.dumps({"title": "Site", "external": {"reach": {"routes": ["/c"]}}}))
    assert _deploy("site", src)["status"] == "pending approval"
    assert seen == [(LISTED, ("/a",), True)]
    assert not task_store.app_actions_approved(task_store.get_app(row["id"]))
    assert _answers(row) == (LISTED, ("/a",), True)
    asyncio.run(app_deploy.reject_pending(task_store.get_app(row["id"])))
    left = app_deploy.validate_app_json({"title": "Site", "external": {"reach": {"routes": ["/d"]}}}, AGENT,
                                        shared=True)
    task_store.upsert_app(AGENT, "", None, "site", blocks=left.blocks(), actions_json=left.actions_json)
    assert _answers(row) == (LISTED, ("/a",), True)


def test_an_import_over_an_app_shuts_nothing(monkeypatch, tmp_path):
    """An import voids the approval on record and waits: the release that
    serves answers with its own list while it waits and after its reject."""
    from services.apps import app_blueprints
    row, _src = _two_releases(monkeypatch)
    bundle = tmp_path / "bundle"
    for rel, text in {"app.json": json.dumps(NARROW), "client/index.html": "<p>imported</p>"}.items():
        (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
        (bundle / rel).write_text(text)
    out = asyncio.run(app_blueprints.import_folder(AGENT, "", None, "site", bundle, template_slug="bundle:site",
                                                   tasks=None, cold=True))
    assert out["status"] == "pending approval", out
    assert not task_store.app_actions_approved(task_store.get_app(row["id"]))
    assert _answers(row) == (LISTED, ("/a",), True)
    asyncio.run(app_deploy.reject_pending(task_store.get_app(row["id"])))
    assert not task_store.app_actions_approved(task_store.get_app(row["id"]))
    assert _answers(row) == (LISTED, ("/a",), True)


def test_a_roll_back_shuts_until_its_manifest_is_approved_by_any_road(monkeypatch):
    """The release a roll back brought back answers once the manifest
    approved on the row is its own: by the card, or by an approval written
    on any other road, and the record of the roll back goes with it."""
    row, _src = _two_releases(monkeypatch)
    back = _roll_back(row)
    assert releases.rolled_back(back) == {1} and releases.current_number(back) == 1
    task_store.approve_app_actions(back["id"], task_store.manifest_sig(back), OWNER)
    assert _answers(row) == (LISTED, ("/a", "/b"), True)
    task_store.clear_app_approval(back["id"])
    assert _answers(row) == (ROLLED_BACK, (), False)
    r = client.post(f"/v1/apps/{row['id']}/approve", json={"sig": task_store.manifest_sig(back)})
    assert r.status_code == 200, r.text
    assert releases.rolled_back(task_store.get_app(row["id"])) == frozenset()
    # The record gone, an import over it shuts nothing.
    task_store.clear_app_approval(back["id"])
    assert _answers(row) == (LISTED, ("/a", "/b"), True)


def test_after_a_roll_back_an_import_and_its_reject_leave_it_shut(monkeypatch, tmp_path):
    from services.apps import app_blueprints
    row, _src = _two_releases(monkeypatch)
    _roll_back(row)
    bundle = tmp_path / "bundle"
    for rel, text in {"app.json": json.dumps(NARROW), "client/index.html": "<p>imported</p>"}.items():
        (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
        (bundle / rel).write_text(text)
    out = asyncio.run(app_blueprints.import_folder(AGENT, "", None, "site", bundle, template_slug="bundle:site",
                                                   tasks=None, cold=True))
    assert out["status"] == "pending approval", out
    assert _answers(row) == (ROLLED_BACK, (), False)
    asyncio.run(app_deploy.reject_pending(task_store.get_app(row["id"])))
    assert _answers(row) == (ROLLED_BACK, (), False)
    back = task_store.get_app(row["id"])
    assert client.post(f"/v1/apps/{row['id']}/approve", json={"sig": task_store.manifest_sig(back)}).status_code == 200
    assert _answers(row) == (LISTED, ("/a", "/b"), True)


def test_a_roll_back_to_the_approved_manifest_answers_at_once(monkeypatch):
    row, src = _two_releases(monkeypatch, second=WIDE)
    back = _roll_back(row)
    assert releases.current_number(back) == 1 and releases.rolled_back(back) == frozenset()
    assert _answers(row) == (LISTED, ("/a", "/b"), True)


def test_a_roll_back_that_stopped_before_the_row_moved_shuts_nothing(monkeypatch):
    """The record names the release it brings back: a roll back that stops
    after writing it leaves the release that serves answering, also when
    the approval on record changes later."""
    row, _src = _two_releases(monkeypatch)

    def _damaged(row_, n):
        raise releases.ReleaseDamaged(str(n))

    monkeypatch.setattr(releases, "point_to", _damaged)
    with pytest.raises(releases.ReleaseDamaged):
        asyncio.run(app_deploy.rollback_folder(task_store.get_app(row["id"]), by_person=False))
    still = task_store.get_app(row["id"])
    assert releases.rolled_back(still) == {1} and releases.current_number(still) == 2
    assert _answers(row) == (LISTED, ("/a",), True)
    task_store.clear_app_approval(row["id"])
    assert _answers(row) == (LISTED, ("/a",), True)


@pytest.mark.parametrize("first", [
    {"title": "Site", "external": {"reach": {"routes": ["/c"]}}},
    NARROW,
], ids=["another manifest", "the approved manifest"])
def test_a_second_roll_back_that_stopped_keeps_the_first_shut(monkeypatch, first):
    """A second roll back that stops after its record and before the row
    moves leaves the release the first one brought back shut: the record
    keeps every number until the row has moved, whether the release it was
    to bring back carries another manifest or the approved one."""
    row, src = _live("site", first)
    for manifest in ({"title": "Site", "external": {"reach": {"routes": ["/b"]}}}, NARROW):
        (src / "app.json").write_text(json.dumps(manifest))
        out = _deploy("site", src)
        if out["status"] == "pending approval":
            asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    from unittest.mock import AsyncMock
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification",
                        AsyncMock(return_value=[]))
    _link(task_store.get_app(row["id"]))
    assert releases.current_number(task_store.get_app(row["id"])) == 3
    assert _answers(_roll_back(row)) == (ROLLED_BACK, (), False)

    def _damaged(row_, n):
        raise releases.ReleaseDamaged(str(n))

    monkeypatch.setattr(releases, "point_to", _damaged)
    with pytest.raises(releases.ReleaseDamaged):
        asyncio.run(app_deploy.rollback_folder(task_store.get_app(row["id"]), by_person=False))
    still = task_store.get_app(row["id"])
    assert releases.current_number(still) == 2 and 2 in releases.rolled_back(still)
    assert _answers(row) == (ROLLED_BACK, (), False)


def test_no_record_of_a_roll_back_outlives_the_next_release(monkeypatch):
    """A release that goes live removes the record, so one that cannot be
    read shuts the app until then and no longer."""
    row, src = _two_releases(monkeypatch)
    (releases.app_release_dir(row) / releases.ROLLED_BACK_NAME).write_text("two\n")
    outside_reach.forget(row["id"])
    assert _answers(row) == (outside_reach.RECORD, (), False)
    (src / "app.json").write_text(json.dumps({"title": "Site", "external": {"reach": {"routes": ["/c"]}}}))
    out = _deploy("site", src)
    asyncio.run(app_deploy.approve_pending(task_store.get_app(out["app_id"]), OWNER))
    assert _answers(row) == (LISTED, ("/c",), True)


def test_a_shut_app_is_told_as_it_is(people, monkeypatch):
    """The card and a new link's refusal say why an app opens nothing: no
    list, a roll back nobody approved, or a release that cannot be read."""
    from api.apps import apps as apps_api
    from api.sharing import shares
    row, _src = _two_releases(monkeypatch)
    body = {"target_kind": "app", "target_id": row["id"], "scope": "external"}

    def _told() -> tuple[str, str]:
        shaped, = apps_api.shape_app_rows([task_store.get_app(row["id"])], _user())
        r = client.post("/v1/shares", json=body)
        return shaped["external"]["outside_shut"], r.json()["detail"] if r.status_code == 400 else ""

    assert _told() == ("", "")
    back = _roll_back(row)
    assert _told() == (ROLLED_BACK, shares.ROLLED_BACK_FOR_A_LINK)
    assert client.post(f"/v1/apps/{row['id']}/approve", json={"sig": task_store.manifest_sig(back)}).status_code == 200
    (releases.live_release_dir(task_store.get_app(row["id"])) / "app.json").write_text("{not json")
    outside_reach.forget(row["id"])
    assert _told() == (CLOSED, shares.CLOSED_FOR_A_LINK)
    listless = _folder_app({"title": "Old"}, slug="old")
    body = {"target_kind": "app", "target_id": listless["id"], "scope": "external"}
    shaped, = apps_api.shape_app_rows([listless], _user())
    r = client.post("/v1/shares", json=body)
    assert shaped["external"]["outside_shut"] == NOLIST and r.json()["detail"] == shares.NO_LIST_FOR_A_LINK


# ── the serving release's own words, and the rule's other readers ─────────


def _waiting(row: dict, manifest: dict) -> dict:
    """``row`` with ``manifest`` waiting for approval, as a deploy leaves it."""
    m = app_deploy.validate_app_json(manifest, AGENT, shared=not row.get("username"))
    task_store.upsert_app(AGENT, row.get("username") or "", row.get("owner_sub"), row["slug"], blocks=m.blocks(),
                          actions_json=m.actions_json)
    return task_store.set_deploy_state(row["id"], deploy_state=task_store.DEPLOY_PENDING, pending_release=9)


def test_the_bot_check_is_the_serving_release_s(upstream, monkeypatch):
    checked: list[str] = []

    async def _check(request, row):
        checked.append(request.url.path)

    monkeypatch.setattr(external, "_require_challenge", _check)
    row = _folder_app(LISTED_APP)
    _install(row, upstream.server_port)
    _link(row)
    bearer = _claim()
    # A waiting release that drops the check changes nothing for visitors.
    _waiting(row, {"external": {"reach": {"routes": ["/slots", "/book", "/live"], "state": ["public"]}}})
    assert client.post(f"/s/{TOKEN}/api/book", headers=bearer).status_code == 200
    assert checked == [f"/s/{TOKEN}/api/book"]


def test_the_login_s_lifetime_is_the_serving_release_s():
    row = _folder_app({**LISTED_APP, "external": {**LISTED_APP["external"], "session_days": 7}})
    _link(row)
    _waiting(row, {**LISTED_APP, "external": {**LISTED_APP["external"], "session_days": 90}})
    r = client.post(f"/s/{TOKEN}/session", json={"token": "a-session"}, headers={"Origin": "http://testserver"})
    assert r.status_code == 200, r.text
    assert "Max-Age=604800" in r.headers["set-cookie"]


def test_a_roll_back_is_judged_by_the_release_it_brings_back(people):
    row, src = _live("studio", {**FILMS, "external": {"reach": {"routes": ["/a"]}}})
    (src / "app.json").write_text(json.dumps({"title": "Studio", "external": {"reach": {}}}))
    out = _deploy("studio", src)
    if out["status"] == "pending approval":
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), OWNER))
    _link(task_store.get_app(row["id"]))
    # What serves reads no folder; the release before does.
    current = task_store.get_app(row["id"])
    assert not outside_reach.needs_manager(current)
    with pytest.raises(app_deploy.DeployError, match="A manager of this agent rolls this app back"):
        asyncio.run(app_deploy.rollback_folder(current, by_person=True, by_sub=EDITOR))


def test_a_pick_alone_puts_an_app_under_the_manager_rule(people):
    from storage.agents import outside_store
    row, src = _live("studio", FILMS)
    assert not outside_reach.needs_manager(row)
    outside_store.update(AGENT, add_apps=[{"app_id": row["id"], "methods": []}])
    assert outside_reach.needs_manager(task_store.get_app(row["id"]))
    (src / "client" / "index.html").write_text("<p>two</p>")
    assert _deploy("studio", src)["manager_approves"] is True
    with pytest.raises(app_deploy.DeployError, match="A manager of this agent approves"):
        asyncio.run(app_deploy.approve_pending(task_store.get_app(row["id"]), EDITOR))


def test_a_linked_personal_app_takes_no_release_that_names_a_folder():
    row = task_store.upsert_app(AGENT, "owner", OWNER, "page", title="Page",
                                rel_path="users/owner/workspace/apps/page", kind="folder")
    _link(row)
    row = _waiting(row, {"external": {"reach": {}}, "files": {"read": ["workspace/notes"]}})
    assert outside_picks.approval_refusal(row, OWNER) == f"{outside_reach.PERSONAL_NO_LINK} Stop the link first."


# ── telling the app's writer, and a visitor's words ─────────────────────────


def test_a_refused_route_is_told_to_the_app_s_log_once_a_minute(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(outside_reach.time, "monotonic", lambda: clock[0])
    first = outside_reach._log_line("app", "/owner/settings")
    assert "/owner/settings" in first and "1 refused" in first
    assert outside_reach._log_line("app", "/x") == "" and outside_reach._log_line("app", "/y") == ""
    clock[0] += 61
    again = outside_reach._log_line("app", "/<script>")
    assert "a path with other characters" in again and "<script>" not in again and "3 refused" in again
    assert "a path with other characters" in outside_reach._log_line("other", "/" + "a" * 90)


def test_a_release_that_could_not_be_read_is_read_again():
    row = _folder_app(LISTED_APP)
    live = releases.live_release_dir(row)
    kept = (live / "app.json").read_text()
    (live / "app.json").write_text("{not json")
    outside_reach.forget(row["id"])
    assert outside_reach.serving(row).state == CLOSED
    (live / "app.json").write_text(kept)
    assert outside_reach.serving(row).state == LISTED

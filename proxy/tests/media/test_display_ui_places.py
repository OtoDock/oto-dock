"""Where ``display_ui`` reads and saves a page: one call through the vendored
interceptor with the manifest's own declarations, the platform's judge route,
the tool and ``POST /v1/hooks/ui``, each the real one, over one temp tree. On
a paired computer the tool holds the judge's answer. On the platform's own
machine no declaration is handed out, and the hook judges the place alone.
"""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.path_policy import SecurityContext
from core import placement
from core.session import session_state
from tests._paths import CUSTOM_MCPS
from tests.conftest import live_session_token

MCP_DIR = CUSTOM_MCPS / "display-mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import display_server as d
from satellite._vendored import stdio_path_interceptor as interceptor

AGENT = "ui-places"
SID = "sess-ui-places"
WAY_OUT = "Leave 'save_path' out, or name a place in your workspace."
client = TestClient(app)


def _declarations() -> list[dict]:
    from core.remote.remote_mcp_rewrite import _tool_arg_paths_env
    from services.mcp import mcp_manifest_parse
    return json.loads(_tool_arg_paths_env(mcp_manifest_parse._parse_manifest(MCP_DIR / "manifest.json")))


class _Computer:
    """A session on a paired computer (or on the platform's own machine) and
    the folder the synced agent has there. ``call`` is one ``display_ui``."""

    def __init__(self, tmp_path, monkeypatch, *, role="manager", username="alice", paired=True,
                 full_fs=False, admin_agent=False):
        self.platform = tmp_path / "platform"
        self.home = tmp_path / "home" / "dave"
        self.agents = self.home / ".oto-dock" / "agents"
        self.tree = self.agents / AGENT
        for root in (self.platform / AGENT, self.tree):
            for folder in ("workspace", "knowledge", "config", "users/alice/workspace", "users/bob/workspace"):
                (root / folder).mkdir(parents=True)
        monkeypatch.setattr(config, "AGENTS_DIR", self.platform)
        monkeypatch.setattr("auth.path_policy._AGENTS_DIR", self.platform.resolve())
        self.paired = paired
        where = {"placement": placement.PlacementCapabilities(
            kind=placement.KIND_USER_REMOTE, machine_id="m", home_dir=str(self.home),
            agents_dir=str(self.agents), os="linux", allow_full_fs=full_fs)} if paired else {}
        self.ctx = SecurityContext(role=role, username=username, agent=AGENT, is_admin_agent=admin_agent, **where)
        session_state.set_session_security(SID, self.ctx)
        bearer = {"Authorization": f"Bearer {live_session_token(SID, AGENT, '')}"}

        async def _ok(*a, **kw):
            return None
        for module in ("artifacts", "paths"):
            monkeypatch.setattr(f"api.hooks.{module}.verify_session_match_async", _ok)
        monkeypatch.setattr("api.media.uploads._push_upload_to_active_remote_sessions", _ok)

        def _judge_route(endpoint, body, timeout=10.0):
            answer = client.post(endpoint, json=body, headers=bearer)
            assert answer.status_code == 200, answer.text
            return answer.json()
        monkeypatch.setattr(interceptor, "_hook_post", _judge_route)

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def post(self, url, json=None, headers=None):
                return client.post("/v1/hooks/ui", json=json, headers=bearer)
        monkeypatch.setattr(d, "httpx", SimpleNamespace(
            AsyncClient=_Client, Timeout=lambda *a, **kw: None, HTTPStatusError=d.httpx.HTTPStatusError))
        monkeypatch.setattr(d, "SESSION_ID", SID)
        root = self.tree if paired else self.platform / AGENT
        monkeypatch.setenv("OTO_WORKSPACE_DIR", str(
            root / "users" / username / "workspace" if username else root / "workspace"))
        monkeypatch.setenv("OTO_USERNAME", username)
        self.opened: list[str] = []
        read = d._read_artifact_file
        monkeypatch.setattr(d, "_read_artifact_file", lambda raw: self.opened.append(raw) or read(raw))

    def call(self, **arguments) -> tuple[str, str, str]:
        """``(the tool's words, the page's place, its content)``: the last
        two are "" for a page that was not shown."""
        if self.paired:
            line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "display_ui", "arguments": arguments}}).encode() + b"\n"
            to_tool, to_engine = interceptor._process_inbound_line(line, _declarations(), SID)
            if to_engine:
                return json.loads(to_engine)["error"]["message"], "", ""
            arguments = json.loads(to_tool)["params"]["arguments"]
        queue = session_state.get_permission_queue(SID)
        while not queue.empty():
            queue.get_nowait()
        words = asyncio.run(d._handle_display_ui(arguments))[0].text
        if queue.empty():
            return words, "", ""
        place = queue.get_nowait()["path"]
        return words, f"/{place}", (self.platform / AGENT / place).read_text()

    def edit(self, rel: str, text: str) -> None:
        """What the engine's own Edit leaves in the computer's copy."""
        page = self.tree / rel
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(text)


@pytest.fixture
def computer(tmp_path, monkeypatch):
    def build(**kw):
        return _Computer(tmp_path, monkeypatch, **kw)
    yield build
    session_state._session_security.pop(SID, None)
    queue = session_state.get_permission_queue(SID)
    while not queue.empty():
        queue.get_nowait()


def _forms(c: _Computer) -> list[str]:
    """One place in the session's form, in the computer's own and relative."""
    return ["/users/alice/workspace/ui/board.html", f"{c.tree}/users/alice/workspace/ui/board.html", "ui/board.html"]


# ───────────────────────── a paired computer ────────────────────────────────


def test_the_page_lands_at_the_place_each_form_names(computer):
    c = computer()
    for i, form in enumerate(_forms(c)):
        words, place, html = c.call(html=f"<p>{i}</p>", save_path=form)
        assert (place, html) == ("/users/alice/workspace/ui/board.html", f"<p>{i}</p>"), (form, words)
        assert "/users/alice/workspace/ui/board.html" in words
    assert c.opened == []


def test_a_page_is_shown_again_by_each_form(computer):
    c = computer()
    for i, form in enumerate(_forms(c)):
        c.edit("users/alice/workspace/ui/board.html", f"<b>{i}</b>")
        words, place, html = c.call(save_path=form)
        assert (place, html) == ("/users/alice/workspace/ui/board.html", f"<b>{i}</b>"), (form, words)
    assert c.opened == [f"{c.tree}/users/alice/workspace/ui/board.html"] * 3


def test_the_path_an_answer_gave_shows_the_page_again(computer):
    c = computer()
    _words, place, _html = c.call(html="<p>1</p>", title="Trip")
    assert place.startswith("/users/alice/workspace/generated-ui/trip-")
    c.edit(place[1:], "<p>2</p>")
    assert c.call(save_path=place)[1:] == (place, "<p>2</p>")
    c.edit("users/alice/workspace/ui/board.html", "<p>3</p>")
    assert c.call(save_path="ui/board")[1:] == ("/users/alice/workspace/ui/board.html", "<p>3</p>")


def test_a_shared_chat_reads_and_saves_in_the_shared_workspace(computer):
    c = computer(username="")
    for form in ("/workspace/board.html", f"{c.tree}/workspace/board.html", "board.html"):
        assert c.call(html="<p>s</p>", save_path=form)[1] == "/workspace/board.html"
        c.edit("workspace/board.html", "<p>e</p>")
        assert c.call(save_path=form)[1:] == ("/workspace/board.html", "<p>e</p>")


@pytest.mark.parametrize("form", ["/workspace/shared.html", "{tree}/workspace/shared.html"])
def test_a_viewer_shows_a_shared_page_again(computer, form):
    c = computer(role="viewer", username="bob")
    c.edit("workspace/shared.html", "<p>shared</p>")
    words, place, html = c.call(save_path=form.format(tree=c.tree))
    assert (place, html) == ("/users/bob/workspace/shared.html", "<p>shared</p>"), words
    assert not (c.platform / AGENT / "workspace" / "shared.html").exists()


def _outside(c: _Computer) -> list[str]:
    for rel in ("users/bob/workspace/a.html", "config/a.html"):
        c.edit(rel, "<p>not yours</p>")
    other = c.agents / "other" / "workspace"
    other.mkdir(parents=True)
    for page in (other / "a.html", c.home.parent / "a.html", c.home / ".oto-dock" / "a.html"):
        page.write_text("<p>not yours</p>")
    return ["/users/bob/workspace/a.html", f"{c.tree}/users/bob/workspace/a.html", "../../bob/workspace/a.html",
            "/config/a.html", f"{other}/a.html", f"{c.home.parent}/a.html", f"{c.home}/.oto-dock/a.html",
            "/users/alice/../bob/workspace/a.html", "../../../../a.html"]


@pytest.mark.parametrize("html", ["", "<p>mine</p>"])
def test_a_place_outside_the_chats_reach_is_refused_and_the_sentence_says_the_way_out(computer, html):
    """No page is read there, and none is saved. A call that follows the
    sentence shows the page."""
    c = computer(role="editor")
    for path in _outside(c):
        words, place, _ = c.call(save_path=path, **({"html": html} if html else {}))
        assert place == "" and "not yours" not in words, path
        assert words.endswith(WAY_OUT) and "'save_path' is " in words, words
    assert c.opened == [] and list((c.platform / AGENT).rglob("*.html")) == []
    assert c.call(html="<p>1</p>")[1].startswith("/users/alice/workspace/generated-ui/")
    assert c.call(html="<p>2</p>", save_path="a.html")[1:] == ("/users/alice/workspace/a.html", "<p>2</p>")


@pytest.mark.parametrize("path", ["/context/a.html", "/tmp/a.html", "/home/erin/a.html", "/etc/a.html"])
def test_a_folder_of_the_computer_is_refused_where_it_is_paired_for_the_home_alone(computer, path):
    words, place, _ = computer().call(html="<p>x</p>", save_path=path)
    assert place == "" and words.endswith(WAY_OUT), words


def test_a_place_the_chat_may_read_and_not_write_is_shown_from_its_own_folder(computer):
    c = computer(role="viewer")
    assert c.call(html="<p>x</p>", save_path="/knowledge/guide.html")[1] == (
        "/users/alice/workspace/generated-ui/guide.html")


@pytest.mark.parametrize("full_fs, path", [(False, "{home}/Desktop/plan.html"), (False, "~/Desktop/plan.html"),
                                           (True, "/srv/pages/plan.html")])
def test_a_place_of_the_computer_itself_is_shown_from_the_chats_own_folder(computer, full_fs, path):
    """The platform saves its own copy: the page goes where it keeps pages,
    by the last name asked for."""
    c = computer(full_fs=full_fs)
    words, place, html = c.call(html="<p>x</p>", save_path=path.format(home=c.home))
    assert (place, html) == ("/users/alice/workspace/generated-ui/plan.html", "<p>x</p>"), words


@pytest.mark.parametrize("role, username, folder", [
    ("viewer", "alice", "/users/alice/workspace"), ("editor", "alice", "/users/alice/workspace"),
    ("admin", "alice", "/users/alice/workspace"), ("manager", "", "/workspace"), ("admin", "", "/workspace")])
@pytest.mark.parametrize("admin_agent", [False, True])
def test_it_is_the_chats_own_folder_for_every_role(computer, role, username, folder, admin_agent):
    c = computer(role=role, username=username, admin_agent=admin_agent)
    before = set((c.platform / AGENT).rglob("*"))
    assert c.call(html="<p>x</p>", save_path=f"{c.home}/plan.html")[1] == f"{folder}/generated-ui/plan.html"
    page = c.platform / AGENT / folder[1:] / "generated-ui"
    assert set((c.platform / AGENT).rglob("*")) - before == {page, page / "plan.html"}


def test_a_page_of_the_computer_is_read_where_the_chat_reaches_it(computer):
    c = computer()
    (c.home / "plan.html").write_text("<p>plan</p>")
    for form in (f"{c.home}/plan.html", "~/plan.html"):
        assert c.call(save_path=form)[1:] == ("/users/alice/workspace/generated-ui/plan.html", "<p>plan</p>")


def test_a_missing_page_is_named_as_it_was_judged(computer):
    c = computer()
    assert c.call(save_path="ui/none.html")[0].startswith(
        f"Error: no artifact file found at '{c.tree}/users/alice/workspace/ui/none.html'")


def test_an_address_names_no_page(computer):
    c = computer(full_fs=True)
    for path in ("https://example.com/a.html", "file:///a.html"):
        for html in ("", "<p>x</p>"):
            words, place, _ = c.call(save_path=path, **({"html": html} if html else {}))
            assert place == "" and "An address is not the path of a file." in words and words.endswith(WAY_OUT)
    assert c.opened == []


@pytest.mark.parametrize("folder", ["{home}", "{tree}/users/alice/workspace", "~", "/users/alice/workspace"])
def test_a_folder_is_no_page_and_has_no_page_beside_it(computer, folder):
    """A page beside a folder lies above what the answer names."""
    c = computer()
    for beside in (c.home.parent / "dave.html", c.tree / "users" / "alice" / "workspace.html"):
        beside.write_text("<p>beside</p>")
    words, place, _ = c.call(save_path=folder.format(home=c.home, tree=c.tree))
    assert place == "" and "beside" not in words, words
    assert words.startswith("Error: no artifact file found")


def test_a_protected_folder_holds_no_page(computer):
    c = computer()
    c.edit("users/alice/.claude/settings.json", "{}")
    for path in ("/users/alice/.claude/settings.json", f"{c.tree}/users/alice/.CLAUDE/settings.json",
                 "../.claude/settings.json"):
        assert c.call(save_path=path)[1] == "", path
    assert c.opened == []


# ───────────────────────── the hook's mapping ───────────────────────────────


WINDOWS = "C:/Users/frank/OtoDock/agents"


@pytest.mark.parametrize("raw, place", [
    (f"{WINDOWS}/{AGENT}/users/alice/workspace/ui/a.html", "/users/alice/workspace/ui/a.html"),
    (f"c:\\Users\\frank\\otodock\\agents\\{AGENT}\\workspace\\a.html", "/workspace/a.html"),
    ("/workspace/a.html", "/workspace/a.html"),
    ("ui/a.html", "ui/a.html"),
    ("C:/Users/frank/Desktop/a.html", ""),
    (f"{WINDOWS}/other/workspace/a.html", ""),
    (f"{WINDOWS}/{AGENT}-2/workspace/a.html", ""),
    ("//host/share/a.html", ""),
])
def test_the_hook_reads_a_computers_own_form_as_the_sessions(raw, place):
    from api.hooks import artifacts
    ctx = SecurityContext(
        role="manager", username="alice", agent=AGENT, is_admin_agent=False,
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_USER_REMOTE, machine_id="m", home_dir="C:/Users/frank", agents_dir=WINDOWS,
            os="windows"))
    assert artifacts._asked_place(raw, ctx) == place


@pytest.mark.parametrize("raw", ["/home/dave/a.html", "C:/Users/frank/a.html", "/workspace/a.html", "a\\b.html",
                                 "~/a.html"])
def test_the_hook_takes_a_place_as_written_on_the_platforms_own_machine(raw):
    from api.hooks import artifacts
    ctx = SecurityContext(role="manager", username="alice", agent=AGENT, is_admin_agent=False)
    assert artifacts._asked_place(raw, ctx) == raw


# ───────────────────────── the platform's own machine ───────────────────────


def test_the_platforms_own_machine_keeps_its_ways(computer):
    c = computer(paired=False)
    for path, place in (
            ("/users/alice/workspace/ui/a.html", "/users/alice/workspace/ui/a.html"),
            ("ui/a.html", "/users/alice/workspace/ui/a.html"),
            ("/workspace/a.html", "/workspace/a.html"),
            ("", "/users/alice/workspace/generated-ui/ui-"),
            ("/users/bob/workspace/b.html", "/users/alice/workspace/generated-ui/b.html"),
            ("/etc/c.html", "/users/alice/workspace/generated-ui/c.html"),
            (f"{c.tree}/workspace/d.html", "/users/alice/workspace/generated-ui/d.html")):
        words, landed, html = c.call(html=f"<p>{path}</p>", save_path=path)
        assert landed.startswith(place) and html == f"<p>{path}</p>", words


def test_the_platforms_own_machine_shows_a_page_again(computer):
    c = computer(paired=False)
    page = c.platform / AGENT / "users" / "alice" / "workspace" / "ui" / "a.html"
    page.parent.mkdir()
    for i, form in enumerate(("ui/a.html", "ui/a")):
        page.write_text(f"<p>{i}</p>")
        assert c.call(save_path=form)[1:] == ("/users/alice/workspace/ui/a.html", f"<p>{i}</p>"), form
    assert c.opened == ["ui/a.html", "ui/a"]


def test_no_other_declaration_names_a_folder_of_its_own():
    """Beside display_ui's page, only the media tools' saves name a folder
    (where their own guard puts a bare name) and image search's read joins
    under its workspace."""
    from services.mcp import mcp_manifest_parse
    named = [(p.parent.name, decl.tool, decl.json_path, decl.relative_anchor)
             for p in sorted(CUSTOM_MCPS.glob("*/manifest.json"))
             for decl in mcp_manifest_parse._parse_manifest(p).tool_arg_paths if decl.relative_anchor]
    assets = "workspace:generated-assets"
    assert sorted(named) == sorted([
        ("display-mcp", "display_ui", "save_path", "workspace"),
        ("image-gen-mcp", "generate_image", "save_path", assets),
        ("image-gen-mcp", "edit_image_ai", "save_path", assets),
        ("image-search-mcp", "search_by_image", "image_path", "workspace"),
        ("image-search-mcp", "save_image", "dest_path", "workspace:images"),
        ("music-gen-mcp", "compose_music", "save_path", assets),
        ("music-gen-mcp", "sound_effect", "save_path", assets),
        ("tts-mcp", "generate_speech", "save_path", assets),
        *[("video-gen-mcp", tool, "save_path", assets) for tool in
          ("generate_video", "generate_transition", "edit_video", "finish_video", "fetch_video")],
    ])

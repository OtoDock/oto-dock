"""A community agent's persona in two parts: the community's texts
(``storage/agents/db_personas.py``), what a manager reads, the prompt, and
the move of a persona still one part (``services/community/community_persona.py``).

Load-bearing: the table takes no empty text and no text other than the one
that was shown; one module writes it; an agent is born with its community's
part in the same write as its row and loses its rows with it; a database from
before the table takes it at its next start, no agent changed; the newest ten
texts stay; a manager reads the persona and its earlier texts, nobody else
does; the move's one rule drops no item the community's text does not hold,
and an update writes ``agent.md`` at that move alone.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.providers import UserContext, get_current_user
from storage.agents import agent_store, db_personas
from storage.pg import get_conn

PROXY = Path(__file__).resolve().parents[2]
AGENT = "persona-agent"
COMMUNITY = "# The desk\n\nYou keep the desk in order. Ζητάς πάντα επιβεβαίωση. ✅\n"
MANAGER_SUB, EDITOR_SUB, VIEWER_SUB = "persona-manager", "persona-editor", "persona-viewer"

client = TestClient(app)


@pytest.fixture
def agents_root(tmp_path, monkeypatch):
    root = tmp_path / "agents"
    monkeypatch.setattr(config, "AGENTS_DIR", root)
    return root


@pytest.fixture(autouse=True)
def _clean():
    yield
    app.dependency_overrides.pop(get_current_user, None)


def _as(sub: str, role: str = "member", agent_role: str | None = None) -> None:
    roles = {AGENT: agent_role} if agent_role else {}
    user = UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role=role,
                       agents=list(roles), agent_roles=roles)
    app.dependency_overrides[get_current_user] = lambda: user


def _catalog_agent(root: Path, *, own: str | None, community: str | None = COMMUNITY,
                   baseline: str | None = None, slug: str = AGENT) -> Path:
    """An agent installed from the catalog: its row, its record with the
    installed persona's hash, its community's part when given, and
    ``config/agent.md`` holding ``own``."""
    agent_store.create_agent(slug, "Desk", community_template="desk", community_template_version="1.0.0",
                             community_persona=community)
    agent_store.set_community_template_data(slug, {
        "slug": "desk", "version": "1.0.0",
        "baseline": {"persona": db_personas.sha256(baseline if baseline is not None else COMMUNITY)}})
    agent_dir = root / slug
    (agent_dir / "config").mkdir(parents=True, exist_ok=True)
    if own is not None:
        (agent_dir / "config" / "agent.md").write_text(own, encoding="utf-8")
    return agent_dir


def _put(slug: str, **kw) -> int:
    with get_conn() as conn:
        row_id = db_personas.put(conn, slug, **kw)
        conn.commit()
    return row_id


# ── the table and its one writer ────────────────────────────────────────────


def test_only_the_owner_writes_the_persona_table():
    """The SQL that writes the table is in ``db_personas.py`` alone, and its
    writer is called from the agent's store alone: the creation and the
    update's last write."""
    write_sql = re.compile(r"(INSERT INTO|UPDATE|DELETE FROM)\s+agent_community_personas")
    read_sql = re.compile(r"FROM\s+agent_community_personas")
    writers, readers, callers = set(), set(), set()
    for path in PROXY.rglob("*.py"):
        rel = path.relative_to(PROXY).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/venv/" in rel:
            continue
        text = path.read_text(encoding="utf-8")
        if write_sql.search(text):
            writers.add(rel)
        if read_sql.search(text):
            readers.add(rel)
        if "db_personas.put(" in text:
            callers.add(rel)
    assert writers == {"storage/agents/db_personas.py"}
    assert readers == {"storage/agents/db_personas.py"}
    assert callers == {"storage/agents/agent_store.py"}


@pytest.mark.parametrize("text", ["", "   \n\t\n"])
def test_an_empty_community_text_is_refused(temp_db, text):
    agent_store.create_agent(AGENT, "Desk")
    with pytest.raises(db_personas.PersonaRefused), get_conn() as conn:
        db_personas.put(conn, AGENT, version="1.0.0", text=text, why="update")
    assert db_personas.current(AGENT) is None


def test_the_community_part_refuses_a_text_it_was_not_shown(temp_db):
    agent_store.create_agent(AGENT, "Desk")
    with pytest.raises(db_personas.PersonaRefused), get_conn() as conn:
        db_personas.put(conn, AGENT, version="1.1.0", text=COMMUNITY + "more",
                        why="update", expected_sha=db_personas.sha256(COMMUNITY))
    assert db_personas.current(AGENT) is None
    _put(AGENT, version="1.1.0", text=COMMUNITY, why="update",
         expected_sha=db_personas.sha256(COMMUNITY))
    assert db_personas.current(AGENT)["text"] == COMMUNITY


@pytest.mark.parametrize("why", ["because", "", "Install"])
def test_an_unknown_reason_is_refused(temp_db, why):
    """A row is the community's text at an install or at an update, no
    other reason."""
    assert db_personas.WHYS == ("install", "update")
    agent_store.create_agent(AGENT, "Desk")
    with pytest.raises(db_personas.PersonaRefused), get_conn() as conn:
        db_personas.put(conn, AGENT, version="1.0.0", text="x", why=why)


def test_the_table_holds_community_texts_only(temp_db):
    """No release holds the table: it has no kind, and ``put`` takes none."""
    with get_conn() as conn:
        columns = {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'agent_community_personas'")}
    assert "kind" not in columns and {"agent", "version", "text", "sha256", "why"} <= columns
    agent_store.create_agent(AGENT, "Desk")
    with pytest.raises(TypeError), get_conn() as conn:
        db_personas.put(conn, AGENT, kind="own", version="1.0.0", text="x", why="update")


def test_an_agent_is_born_with_its_community_part_in_one_write(temp_db):
    agent_store.create_agent(AGENT, "Desk", community_template="desk", community_template_version="1.0.0",
                             community_persona=COMMUNITY)
    part = db_personas.current(AGENT)
    assert part["text"] == COMMUNITY and part["version"] == "1.0.0"
    assert part["sha256"] == db_personas.sha256(COMMUNITY)
    with pytest.raises(db_personas.PersonaRefused):
        agent_store.create_agent("blank-agent", "Blank", community_template="desk",
                                 community_template_version="1.0.0", community_persona="  ")
    assert not agent_store.agent_exists("blank-agent")


def test_the_text_is_not_in_the_agents_row(temp_db):
    agent_store.create_agent(AGENT, "Desk", community_template="desk", community_template_version="1.0.0",
                             community_persona=COMMUNITY)
    assert COMMUNITY not in repr(agent_store.get_agent(AGENT))


def test_an_agents_persona_rows_go_with_it(temp_db):
    agent_store.create_agent(AGENT, "Desk", community_template="desk", community_template_version="1.0.0",
                             community_persona=COMMUNITY)
    _put(AGENT, version="1.1.0", text="newer", why="update")
    agent_store.delete_agent(AGENT)
    with get_conn() as conn:
        left = conn.execute("SELECT count(*) AS n FROM agent_community_personas WHERE agent = %s",
                            (AGENT,)).fetchone()["n"]
    assert left == 0


def test_the_newest_ten_stay(temp_db):
    agent_store.create_agent(AGENT, "Desk", community_template="desk", community_template_version="1.0.0",
                             community_persona=COMMUNITY)
    for n in range(14):
        _put(AGENT, version=f"1.{n + 1}.0", text=f"community {n}", why="update")
    kept = db_personas.kept(AGENT)
    assert len(kept) == db_personas.KEEP - 1          # beside the community's part itself
    assert db_personas.kept_text(AGENT, kept[-1]["id"])["text"] == "community 4"
    assert db_personas.current(AGENT)["text"] == "community 13"


def test_a_database_from_2_0_takes_the_table_and_changes_no_agent(temp_db):
    """A database from 2.0 has no table: the next start's schema pass makes
    it, empty, and changes no agent's row or record."""
    from storage.schema import init_schema
    agent_store.create_agent(AGENT, "Desk", community_template="desk", community_template_version="1.0.0")
    agent_store.set_community_template_data(AGENT, {"slug": "desk", "version": "1.0.0",
                                                    "baseline": {"persona": "abc"}})
    before = (agent_store.get_agent(AGENT), agent_store.get_community_template_data(AGENT))
    with get_conn() as conn:
        conn.execute("DROP TABLE agent_community_personas")
        conn.commit()
    with get_conn() as conn:
        init_schema(conn)
        conn.commit()
    agent_store._invalidate_cache()
    assert db_personas.current(AGENT) is None and db_personas.kept(AGENT) == []
    assert (agent_store.get_agent(AGENT), agent_store.get_community_template_data(AGENT)) == before


def test_the_first_start_changes_no_agent(temp_db, agents_root):
    """A community agent in 2.0's shape (its ``agent.md``, its record, no
    persona row) after a start of 2.1 on its database: the same file, the
    same prompt, no row. Nothing moves before a manager's update."""
    import config as app_config
    from configuration import prompts
    from storage.schema import migrate_database
    agent_dir = _catalog_agent(agents_root, own=COMMUNITY, community=None)
    persona_file = agent_dir / "config" / "agent.md"
    before = (persona_file.read_bytes(), prompts.build_agent_prompt(AGENT))
    assert before[1] and before[1].startswith(COMMUNITY)
    with get_conn() as conn:
        conn.execute("DROP TABLE agent_community_personas")
        conn.commit()
    with get_conn() as conn:
        migrate_database(conn, app_config.PINNED_OTODOCK_VERSION)
        conn.commit()
    agent_store._invalidate_cache()
    assert (persona_file.read_bytes(), prompts.build_agent_prompt(AGENT)) == before
    assert db_personas.current(AGENT) is None and db_personas.kept(AGENT) == []


def test_a_backup_holds_the_persona_table():
    """The backup dumps the whole database: no table is left out, so a
    restore brings the persona texts back with the agents' rows."""
    backup = (PROXY.parent / "scripts" / "backup.sh").read_text(encoding="utf-8")
    dumps = [line for line in backup.splitlines() if "pg_dump" in line and not line.lstrip().startswith("#")]
    assert dumps and not any(flag in line for line in dumps for flag in ("--exclude-table", " -T ", "--table", " -t "))


# ── what a manager reads ────────────────────────────────────────────────────


def test_the_view_of_an_agent_in_two_parts(temp_db, agents_root):
    from services.community import community_persona
    _catalog_agent(agents_root, own="")
    view = community_persona.view(AGENT)
    assert view["parts"] == "two" and view["community"] == COMMUNITY and view["version"] == "1.0.0"
    assert set(view) == {"parts", "community", "version", "kept", "weekly"} and view["kept"] == []


def test_the_view_of_a_whole_agent(temp_db, agents_root):
    from services.community import community_persona
    _catalog_agent(agents_root, own=COMMUNITY, community=None)
    view = community_persona.view(AGENT)
    assert view["parts"] == "whole" and view["community"] is None
    assert "unchanged" not in view


def test_an_agent_a_person_made_has_no_community_part(temp_db, agents_root):
    from services.community import community_persona
    agent_store.create_agent(AGENT, "Mine")
    assert community_persona.view(AGENT)["parts"] == "none"
    agent_store.create_agent("local-agent", "Local", community_template="local:desk")
    assert community_persona.view("local-agent")["parts"] == "none"


def test_the_difference_is_plain(temp_db):
    """No line of a programmer's diff: removed and added lines in their
    order, two unchanged lines around each change, a gap between changes far
    apart, and a long difference cut with the count of lines left out."""
    from services.community import community_persona
    before = [f"line {i}" for i in range(40)]
    after = list(before)
    after[5] = "line five, changed"
    after[30:31] = []
    chunks = community_persona.persona_diff("\n".join(before), "\n".join(after))
    assert [c["kind"] for c in chunks] == ["same", "removed", "added", "same", "gap", "same", "removed", "same"]
    assert chunks[0]["lines"] == ["line 3", "line 4"] and chunks[2]["lines"] == ["line five, changed"]
    assert chunks[6]["lines"] == ["line 30"]
    assert community_persona.persona_diff("same\n", "same\n") == []
    long = community_persona.persona_diff("", "\n".join(f"new {i}" for i in range(450)))
    assert long[-1] == {"kind": "more", "lines": [], "count": 50}
    assert sum(len(c["lines"]) for c in long) == community_persona.DIFF_MAX_LINES


def test_an_earlier_text_shows_its_difference_with_the_text_after_it(temp_db, agents_root):
    from services.community import community_persona
    _catalog_agent(agents_root, own="", community="old lines\n")
    old = db_personas.current(AGENT)["id"]
    _put(AGENT, version="1.1.0", text="new lines\n", why="update")
    shown = community_persona.kept_text(AGENT, old)
    assert set(shown) == {"id", "version", "why", "by", "at", "text", "diff"} and shown["text"] == "old lines\n"
    assert shown["diff"] == [{"kind": "removed", "lines": ["old lines"]}, {"kind": "added", "lines": ["new lines"]}]
    with pytest.raises(community_persona.PersonaError):
        community_persona.kept_text(AGENT, db_personas.current(AGENT)["id"])


# ── the routes ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("agent_role,status", [("manager", 200), ("editor", 403), ("viewer", 403)])
def test_the_persona_route_is_a_managers(temp_db, agents_root, agent_role, status):
    _catalog_agent(agents_root, own="")
    _as(f"persona-{agent_role}", agent_role=agent_role)
    r = client.get(f"/v1/agents/{AGENT}/persona")
    assert r.status_code == status
    if status == 200:
        assert r.json()["community"] == COMMUNITY
    else:
        assert r.json()["detail"] == "Only a manager of this agent can read its persona."


@pytest.mark.parametrize("who,status", [("admin", 200), ("member", 403), ("api key", 403)])
def test_the_persona_routes_for_an_admin_a_member_and_a_key(temp_db, agents_root, who, status):
    """An admin manages every agent; a member of the platform who does not
    manage this one, and an API key even of its manager, are refused."""
    _catalog_agent(agents_root, own="today\n")
    old = db_personas.current(AGENT)["id"]
    _put(AGENT, version="1.1.0", text="newer\n", why="update")
    if who == "admin":
        _as("persona-admin", role="admin")
    elif who == "member":
        _as("persona-member")
    else:
        user = UserContext(sub=MANAGER_SUB, email="m@test.com", name="m", role="member", agents=[AGENT],
                           agent_roles={AGENT: "manager"}, is_api_key=True)
        app.dependency_overrides[get_current_user] = lambda: user
    assert client.get(f"/v1/agents/{AGENT}/persona").status_code == status
    assert client.get(f"/v1/agents/{AGENT}/persona/kept/{old}").status_code == status


def test_no_route_puts_a_persona_back():
    """No screen offers an earlier ``agent.md`` back: an admin reverts it
    from the config's history."""
    from tests.api.test_route_table_characterization import _walk
    table: list = []
    _walk(app.routes, "", table)
    persona_routes = sorted((r["path"], tuple(sorted(r["methods"]))) for r in table if "/persona" in r["path"])
    assert persona_routes == [("/v1/agents/{agent_slug}/persona", ("GET",)),
                              ("/v1/agents/{agent_slug}/persona/kept/{row_id}", ("GET",)),
                              ("/v1/agents/{agent_slug}/persona/weekly", ("PUT",))]


def test_a_write_of_config_agent_md_leaves_the_community_part(temp_db, agents_root):
    """The agent's own tool writes ``agent.md`` through the files route
    (``tests/mcp/test_agent_config_mcp.py``, ``TestUpdatePersona``: its one
    request); that route reaches no persona text."""
    agent_dir = _catalog_agent(agents_root, own="")
    _as(MANAGER_SUB, agent_role="manager")
    r = client.put(f"/v1/agents/{AGENT}/files/config/agent.md", json={"content": "Answer in Greek.\n"})
    assert r.status_code == 200, r.text
    assert (agent_dir / "config" / "agent.md").read_text() == "Answer in Greek.\n"
    assert db_personas.current(AGENT)["text"] == COMMUNITY and db_personas.kept(AGENT) == []


def test_a_member_finds_the_persona_text_in_no_route(temp_db, agents_root):
    """Every GET route of an agent that a member may call answers without
    the community's text: it lives beside the agent's row, never in it."""
    marker = "PERSONA-MARKER-7f3a"
    _catalog_agent(agents_root, own="", community=COMMUNITY + marker)
    from tests.api.test_route_table_characterization import _walk
    _as(VIEWER_SUB, agent_role="viewer")
    probe = TestClient(app, raise_server_exceptions=False)
    table: list = []
    _walk(app.routes, "", table)
    walked = 0
    for route in table:
        path = route["path"]
        if "GET" not in route["methods"]:
            continue
        params = re.findall(r"{([^}]+)}", path)
        if not path.startswith("/v1/agents/{") or len(params) != 1:
            continue
        r = probe.get(path.replace("{" + params[0] + "}", AGENT))
        walked += 1
        assert marker not in r.text, path
    assert walked > 10


# ── the prompt's order and the head rule ────────────────────────────────────


def _persona(slug: str = AGENT) -> str | None:
    from configuration import prompts
    files = prompts._read_agent_files(slug)
    return files[0][1] if files else None


@pytest.mark.parametrize("own", [COMMUNITY, COMMUNITY + "\nAnswer in Greek.\n", "# Mine\n\nCalm.\n"])
def test_an_agent_without_a_community_part_reads_its_file_byte_for_byte(temp_db, agents_root, own):
    """A community agent before its first update (whole, in 2.0's shape), a
    person's own agent and one from a local folder read ``agent.md`` as it is."""
    _catalog_agent(agents_root, own=own, community=None)
    assert _persona() == own
    agent_store.create_agent("mine", "Mine")
    (agents_root / "mine" / "config").mkdir(parents=True, exist_ok=True)
    (agents_root / "mine" / "config" / "agent.md").write_text(own)
    assert _persona("mine") == own
    agent_store.create_agent("local-desk", "Local", community_template="local:desk")
    (agents_root / "local-desk" / "config").mkdir(parents=True, exist_ok=True)
    (agents_root / "local-desk" / "config" / "agent.md").write_text(own)
    assert _persona("local-desk") == own


def test_the_community_part_comes_first_and_the_own_part_wins(temp_db, agents_root):
    from services.community import community_persona
    _catalog_agent(agents_root, own="Answer in Greek.\n")
    text = _persona()
    assert text == (COMMUNITY.rstrip() + "\n\n---\n\n" + community_persona.OWN_HEADING + "\n\nAnswer in Greek.\n")
    assert text.index(COMMUNITY.rstrip()) < text.index("Answer in Greek.")


@pytest.mark.parametrize("own", [None, "", "  \n\n"])
def test_an_empty_own_part_adds_nothing(temp_db, agents_root, own):
    _catalog_agent(agents_root, own=own)
    assert _persona() == COMMUNITY


def test_a_copy_of_the_community_part_at_the_head_of_agent_md_is_read_once(temp_db, agents_root):
    """In the agent's tool's whitespace (the text stripped, one newline)."""
    from services.community import community_persona
    _catalog_agent(agents_root, own=COMMUNITY.strip() + "\n")
    assert _persona() == COMMUNITY
    (agents_root / AGENT / "config" / "agent.md").write_text("\n" + COMMUNITY.strip() + "\n\nAnswer in Greek.\n")
    assert _persona() == (COMMUNITY.rstrip() + "\n\n---\n\n" + community_persona.OWN_HEADING
                          + "\n\nAnswer in Greek.\n")


def test_words_added_to_the_copys_last_line_keep_the_own_part_whole(temp_db, agents_root):
    own = COMMUNITY.rstrip() + " Always sign as the desk.\n"
    _catalog_agent(agents_root, own=own)
    text = _persona()
    assert text.endswith(own.strip() + "\n") and text.count("You keep the desk in order.") == 2


def test_spaces_after_the_copys_end_still_end_it(temp_db, agents_root):
    _catalog_agent(agents_root, own=COMMUNITY.rstrip() + " \t \nAnswer in Greek.\n")
    text = _persona()
    assert text.count("You keep the desk in order.") == 1 and text.endswith("Answer in Greek.\n")
    (agents_root / AGENT / "config" / "agent.md").write_text(COMMUNITY.rstrip() + "  ")
    assert _persona() == COMMUNITY


def test_a_copy_of_an_earlier_community_text_is_read_once(temp_db, agents_root):
    """A chat that began before an update writes the old text back whole
    with a new line: the one rule reads the old text as a copy."""
    _catalog_agent(agents_root, own="# Old desk\n\nThe old way.\nAnswer in Greek.\n", community="# Old desk\n\nThe old way.\n")
    _put(AGENT, version="1.1.0", text=COMMUNITY, why="update")
    text = _persona()
    assert "The old way." not in text and text.startswith(COMMUNITY.rstrip()) and text.endswith("Answer in Greek.\n")


def test_the_longest_copy_at_the_head_is_the_one_taken():
    """A newer community text that is an older one without its last
    section: an agent.md with the older text and a manager's line keeps the
    manager's line alone as its own, never the cut section."""
    from services.community import community_persona
    older = "# The desk\n\nYou keep the desk in order.\n\n## Old section\n\nSign as ACME.\n"
    newer = "# The desk\n\nYou keep the desk in order.\n"
    own = older + "\nAnswer in Greek.\n"
    assert community_persona.split_head(own, [newer, older]).strip() == "Answer in Greek."
    composed = community_persona.compose([newer, older], own)
    assert composed.endswith("\n\nAnswer in Greek.\n") and "Sign as ACME." not in composed


def test_an_empty_community_part_reads_as_none():
    from services.community import community_persona
    assert community_persona.split_head("anything\n", ["", "  \n"]) is None
    assert community_persona.compose([], "own\n") == "own\n"


def test_an_edited_copy_is_read_whole_after_the_heading(temp_db, agents_root):
    from services.community import community_persona
    edited = COMMUNITY.replace("in order", "tidy")
    _catalog_agent(agents_root, own=edited)
    assert _persona() == (COMMUNITY.rstrip() + "\n\n---\n\n" + community_persona.OWN_HEADING + "\n\n"
                          + edited.strip() + "\n")


def test_an_own_part_that_is_a_link_refuses_the_prompt(temp_db, agents_root, tmp_path):
    agent_dir = _catalog_agent(agents_root, own=None)
    (tmp_path / "elsewhere.md").write_text("elsewhere")
    (agent_dir / "config" / "agent.md").symlink_to(tmp_path / "elsewhere.md")
    assert _persona() is None


def test_a_session_whose_parts_cannot_be_read_does_not_start(temp_db, agents_root, monkeypatch):
    from configuration import prompts
    from core import placement
    from services.community import community_persona
    _catalog_agent(agents_root, own="Answer in Greek.\n")

    def _down(agent):
        raise OSError("the database did not answer")
    monkeypatch.setattr(db_personas, "community_texts", _down)
    with pytest.raises(community_persona.PersonaUnreadable) as refused:
        prompts.build_agent_prompt(AGENT)
    # The family every door shows as a refused start, with its sentence.
    assert isinstance(refused.value, placement.PlacementRefused)
    assert str(refused.value) == community_persona.PERSONA_UNREADABLE


def test_an_agents_cache_that_cannot_load_refuses_the_start(temp_db, agents_root, monkeypatch):
    from configuration import prompts
    from services.community import community_persona
    _catalog_agent(agents_root, own=COMMUNITY, community=None)

    def _down(slug):
        raise OSError("the database did not answer")
    monkeypatch.setattr(agent_store, "get_agent", _down)
    with pytest.raises(community_persona.PersonaUnreadable):
        prompts.build_agent_prompt(AGENT)


def test_a_missing_or_linked_agent_md_still_gives_no_prompt(temp_db, agents_root, tmp_path):
    """As on master: an agent with no agent.md, or one reached through a
    link, builds no prompt, with no refusal."""
    from configuration import prompts
    agent_store.create_agent("own-agent", "Own")
    assert prompts.build_agent_prompt("own-agent") is None
    outside = tmp_path / "outside.md"
    outside.write_text("HOST", encoding="utf-8")
    folder = agents_root / "own-agent" / "config"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "agent.md").symlink_to(outside)
    assert prompts.build_agent_prompt("own-agent") is None


def test_a_persona_in_two_parts_is_not_unconfigured(temp_db, agents_root, monkeypatch):
    """The builder's word decides, with no read of the table."""
    from configuration import prompts
    _catalog_agent(agents_root, own="# Desk\n")
    monkeypatch.setattr(db_personas, "community_texts", lambda _a: 1 / 0)
    assert prompts.persona_is_unconfigured(AGENT, two_parts=True) is False
    assert prompts.persona_is_unconfigured(AGENT) is True


# ── the install ─────────────────────────────────────────────────────────────


def _install(tmp_path, *, community_part: bool | None, persona: str = COMMUNITY, slug: str = AGENT) -> dict:
    """``community_part`` None: the installer's own default."""
    from unittest.mock import AsyncMock, patch

    from services.community.community_agent_installer import (
        install_from_extracted_template,
    )
    from services.community.community_agent_template_store import load_template_from_dir
    from tests.mcp.test_community_agent_installer import _write_template
    template_dir = _write_template(tmp_path / "tpl", slug="desk")
    (template_dir / "agent.md").write_text(persona, encoding="utf-8")
    template = load_template_from_dir(template_dir)
    with patch("services.community.community_catalog.fetch_registry", new=AsyncMock(return_value={"mcps": []})), \
            patch("services.community.community_catalog.fetch_skills_registry", new=AsyncMock(return_value={})), \
            patch("services.mcp.mcp_registry.get_all_manifests", return_value={}), \
            patch("services.engines.subscription_pool.default_execution_layer_for_creator",
                  return_value="claude-code-cli"):
        word = {} if community_part is None else {"community_part": community_part}
        return asyncio.run(install_from_extracted_template(
            template=template, target_slug=slug, installer_user_sub="", installer_role="admin",
            source_label="desk", **word))


def test_a_catalog_install_is_born_in_two_parts(temp_db, agents_root, tmp_path):
    _install(tmp_path, community_part=True)
    assert (agents_root / AGENT / "config" / "agent.md").read_text() == ""
    assert db_personas.current(AGENT)["text"] == COMMUNITY
    record = agent_store.get_community_template_data(AGENT) or {}
    assert record["baseline"]["persona"] == db_personas.sha256(COMMUNITY)
    # What the agent reads is what the same template installed whole reads.
    assert _persona() == COMMUNITY


def test_only_the_catalog_road_gives_a_community_part(temp_db, agents_root, tmp_path):
    """The word defaults to no part; ``install_from_catalog`` alone passes it."""
    _install(tmp_path, community_part=None)
    assert (agents_root / AGENT / "config" / "agent.md").read_text() == COMMUNITY
    assert db_personas.current(AGENT) is None
    callers = [path.relative_to(PROXY).as_posix() for path in (PROXY / "services").rglob("*.py")
               if "community_part=True" in path.read_text(encoding="utf-8")]
    assert callers == ["services/community/community_agent_installer.py"]
    source = (PROXY / "services/community/community_agent_installer.py").read_text(encoding="utf-8")
    road = source[source.index("async def install_from_catalog("):source.index("async def install_from_extracted_template(")]
    assert "community_part=True" in road


def test_a_blank_template_persona_installs_whole(temp_db, agents_root, tmp_path):
    _install(tmp_path, community_part=True, persona="  \n")
    assert db_personas.current(AGENT) is None
    assert (agents_root / AGENT / "config" / "agent.md").read_text() == "  \n"


# ── the move's one rule (``community_persona.managers_part``) ───────────────

PA_TEXT = """# Desk

You keep the desk in order.

## How you work

- Read your tools before you act. Tools come and go,
  so say plainly when one is missing.
- Be concise by default: plain markdown, short concrete answers. Expand only
  when asked or when explaining a complex outcome.
- Learn the user over time.

## Boundaries

Ask before you send anything outside.
"""


def _rule(agent_md: str, *community: str) -> str | None:
    from services.community import community_persona
    return community_persona.managers_part(agent_md, list(community) or [PA_TEXT])


def test_an_unchanged_persona_ends_empty():
    assert _rule(PA_TEXT) == ""
    assert _rule(PA_TEXT.replace("\n\n", "\n\n\n")) == ""


def test_items_added_after_the_whole_text_end_as_those_items():
    assert _rule(PA_TEXT + "\n- Always answer in Greek.\n\nSign as the desk.\n") == (
        "- Always answer in Greek.\n\nSign as the desk.\n")


def test_a_changed_sentence_stays_whole():
    """A wrapped bullet is one item: a word changed in its first line keeps
    the whole bullet, every line of it, and the community's own bullet
    leaves with the rest of its text."""
    edited = PA_TEXT.replace("- Be concise by default: plain markdown, short concrete answers. Expand only",
                             "- Be brief: plain markdown, short answers. Expand only")
    assert _rule(edited) == ("- Be brief: plain markdown, short answers. Expand only\n"
                             "  when asked or when explaining a complex outcome.\n")


def test_a_managers_item_under_a_community_heading_keeps_no_heading():
    edited = PA_TEXT.replace("- Learn the user over time.\n", "- Learn the user over time.\n- Always answer in Greek.\n")
    assert _rule(edited) == "- Always answer in Greek.\n"


def test_a_file_with_no_community_item_is_not_written():
    """Nothing leaves, so nothing is written: the file keeps its layout, three
    blank lines included; no two texts are compared."""
    assert _rule("# Mine\n\n\n\nCalm.\n") is None
    assert _rule("") is None and _rule("  \n\n") is None


def test_blank_lines_between_kept_items_stay_as_they_were():
    mine = "First rule.\n\n\n\nSecond rule.\n- one\n- two\n"
    assert _rule(PA_TEXT + "\n" + mine) == mine
    # Where a community item stood between two kept ones, the blank lines
    # before the second are the ones that stood before it.
    assert _rule("First rule.\n\n## Boundaries\n\n\nSecond rule.\n") == "First rule.\n\n\nSecond rule.\n"


def test_two_kept_items_that_stood_apart_stay_apart():
    """A community item stood between two kept ones with no blank line: one
    blank line keeps them two items."""
    assert _rule("- Always answer in Greek.\n## Boundaries\nSign every email as the desk.\n") == (
        "- Always answer in Greek.\n\nSign every email as the desk.\n")
    assert _rule("## How you work\nFirst.\n## Boundaries\nSecond.\n") == "First.\n\nSecond.\n"


def test_the_first_line_is_read_without_a_byte_order_mark():
    assert _rule("﻿" + PA_TEXT + "\nMine.\n") == "Mine.\n"
    assert _rule(PA_TEXT, "﻿" + PA_TEXT) == ""


def test_a_carriage_return_is_part_of_the_ending():
    crlf = PA_TEXT.replace("\n", "\r\n")
    assert _rule(crlf + "\r\nMine.\r\n") == "Mine.\n"
    assert _rule(PA_TEXT + "\nMine.  \n") == "Mine.  \n"


def test_no_item_outside_the_community_text_is_ever_dropped():
    """A seeded generator: files built of the community's items and of own
    items (a word changed, a trailing space, Greek, emoji), one blank line
    apart, some with CRLF endings or a byte order mark. Every own item is in
    the result, whole and in its order; no community item is; a file with
    no community item is not written."""
    import random
    rng = random.Random(20261203)
    words = ["desk", "order", "Ζητάς", "πάντα", "✅", "plain", "answer", "tools", "calm", "ship"]

    def paragraph() -> list[str]:
        return [" ".join(rng.choice(words) for _ in range(rng.randint(2, 6))) for _ in range(rng.randint(1, 3))]

    def item() -> list[str]:
        kind = rng.random()
        if kind < 0.2:
            return ["## " + " ".join(rng.choice(words) for _ in range(2))]
        if kind < 0.6:
            lines = paragraph()
            return ["- " + lines[0]] + ["  " + line for line in lines[1:]]
        return paragraph()

    def variant(lines: list[str]) -> list[str]:
        out = list(lines)
        k = rng.randrange(len(out))
        how = rng.random()
        if how < 0.4:
            out[k] = out[k] + " "
        elif how < 0.7:
            out[k] = out[k] + " " + rng.choice(words)
        else:
            out[k] = out[k].replace(" ", "  ", 1) if " " in out[k] else out[k] + "!"
        return out

    for _ in range(2000):
        community_items = [item() for _ in range(rng.randint(1, 6))]
        community = "\n\n".join("\n".join(i) for i in community_items) + "\n"
        blocks: list[tuple[bool, list[str]]] = []
        for _ in range(rng.randint(0, 8)):
            if community_items and rng.random() < 0.5:
                blocks.append((False, rng.choice(community_items)))
            elif community_items and rng.random() < 0.5:
                changed = variant(rng.choice(community_items))
                blocks.append(("\n".join(changed) not in {"\n".join(i) for i in community_items}, changed))
            else:
                blocks.append((True, item()))
        known = {"\n".join(i) for i in community_items}
        blocks = [(own and "\n".join(lines) not in known, lines) for own, lines in blocks]
        ending = "\r\n" if rng.random() < 0.2 else "\n"
        text = (ending * 2).join(ending.join(lines) for _own, lines in blocks)
        text = ("﻿" if rng.random() < 0.1 else "") + text + (ending if blocks else "")
        result = _rule(text, community)
        own_blocks = ["\n".join(lines) for own, lines in blocks if own]
        if all(own for own, _ in blocks):
            assert result is None
            continue
        assert result == ("\n\n".join(own_blocks) + "\n" if own_blocks else ""), (text, community, result)


def test_what_leaves_is_a_compared_text_and_what_stays_keeps_its_order():
    """Files with no layout rule: items side by side or apart, blank lines
    of spaces. Every line that leaves is a line of a compared text, the
    lines that stay keep their order, and the items of what stays are the
    file's items that no compared text holds, none run together."""
    import random

    from services.community import community_persona as cp
    rng = random.Random(20261204)
    words = ["desk", "order", "Ζητάς", "✅", "plain", "answer", "tools", "calm"]

    def item() -> list[str]:
        kind = rng.random()
        line = " ".join(rng.choice(words) for _ in range(rng.randint(1, 4)))
        if kind < 0.25:
            return ["## " + line]
        if kind < 0.6:
            return ["- " + line] + (["  " + rng.choice(words)] if rng.random() < 0.3 else [])
        return [line] + ([rng.choice(words)] if rng.random() < 0.3 else [])

    for _ in range(3000):
        community_items = [item() for _ in range(rng.randint(1, 5))]
        community = "\n\n".join("\n".join(i) for i in community_items) + "\n"
        pieces = ["\n".join(rng.choice(community_items) if rng.random() < 0.5 else item())
                  for _ in range(rng.randint(1, 8))]
        text = pieces[0] + "".join(rng.choice(["\n", "\n", "\n\n", "\n  \n", "\n\n\n"]) + piece
                                   for piece in pieces[1:]) + "\n"
        result = _rule(text, community)
        before = cp._lines(text)
        if result is None:
            continue
        after = cp._lines(result)
        compared = {line for line in cp._lines(community)}
        stay = iter(before)
        left: list[str] = []
        for line in (x for x in after if x.strip()):
            for candidate in stay:
                if candidate == line:
                    break
                left.append(candidate)
            else:
                raise AssertionError(("order", text, result))
        left.extend(stay)
        assert all(line in compared for line in left if line.strip()), (text, result)
        known = {tuple(cp._lines(community)[a:b + 1]) for a, b in cp._items(cp._lines(community))}
        mine = [tuple(before[a:b + 1]) for a, b in cp._items(before)]
        assert [tuple(after[a:b + 1]) for a, b in cp._items(after)] == [i for i in mine if i not in known], (
            text, result)


# ── an update and the move (``community_persona.layer``, the updater's tail) ─


@pytest.fixture
def up(tmp_path, temp_db):
    """``tests/mcp/test_community_agent_updater.py``'s agent, installed at
    1.0.0 whole, as 2.0 installed it: ``agent.md`` the template's text, its
    record's hash, no persona row."""
    from services.community import community_agent_updater as upd
    from tests.mcp import test_community_agent_updater as t
    t._install_v1(tmp_path)
    yield t
    upd._jobs.clear()
    upd._agent_locks.clear()


@pytest.fixture
def up_blank(tmp_path, temp_db):
    """The same agent from a template whose persona was blank."""
    from services.community import community_agent_updater as upd
    from tests.mcp import test_community_agent_updater as t
    t._install_v1(tmp_path, persona="")
    yield t
    upd._jobs.clear()
    upd._agent_locks.clear()


THREE = "# P v1\n\nLearn the user over time.\n\nSign as the desk.\n"


@pytest.fixture
def up_three(tmp_path, temp_db):
    """The same agent from a template whose persona is three items."""
    from services.community import community_agent_updater as upd
    from tests.mcp import test_community_agent_updater as t
    t._install_v1(tmp_path, persona=THREE)
    yield t
    upd._jobs.clear()
    upd._agent_locks.clear()


def _version(t, tmp_path, version: str, persona: str, sub: str | None = None):
    from services.community.community_agent_template_store import load_template_from_dir
    return load_template_from_dir(t._template(tmp_path / (sub or f"v{version}"), version, persona=persona))


def _own(t) -> str | None:
    path = t._agent_dir() / "config" / "agent.md"
    return path.read_text(encoding="utf-8") if path.is_file() and not path.is_symlink() else None


def _write_own(t, text: str) -> None:
    (t._agent_dir() / "config" / "agent.md").write_text(text, encoding="utf-8", newline="")


def _rows(t) -> list[dict]:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT version, text, why FROM agent_community_personas WHERE agent=%s ORDER BY id",
            (t.AGENT,)).fetchall()]


def _kept_commits(t) -> list[dict]:
    from services.community import community_persona
    from services.infra import git_writer
    return [c for c in git_writer.log(t._agent_dir() / "config") if c["subject"] == community_persona.KEPT_COMMIT]


def _installed_in_history(t) -> None:
    """``agent.md`` as installed, in the config's history: what a 2.0 update
    that replaced the file committed."""
    from services.infra import git_writer
    config_dir = t._agent_dir() / "config"
    git_writer.commit_paths(config_dir, [config_dir / "agent.md"], "template update: config/agent.md to 1.0.0")


def _two_parts_at_2(t, tmp_path) -> None:
    """The agent's first update, unedited: two parts at 2.0.0."""
    t._apply(t._v2(tmp_path))
    assert db_personas.current(t.AGENT)["text"] == "# P v2" and _own(t) == ""


def _run_apply(t, template, *, sha: str):
    """The apply route's road, its fetch answering ``template``."""
    from unittest.mock import patch

    from services.community import community_agent_updater as upd

    async def fetch(_row):
        return template, template.source_dir, {"slug": "uptpl", "version": template.version}

    async def go():
        with patch.object(upd, "_fetch_new", new=fetch):
            p = t._patches()
            with p[0], p[1], p[2], p[3]:
                out = await upd.apply(t.AGENT, t.ADMIN_SUB, "admin", from_version="1.0.0",
                                      app_consent={a.slug: a.sig for a in template.apps},
                                      check_consent={c.name: c.sig for c in template.checks},
                                      persona_sha256=sha)
                await upd._jobs[t.AGENT]["task"]
        return out, upd.status(t.AGENT)
    return asyncio.run(go())


def _plan(t, template) -> dict:
    from unittest.mock import patch

    from services.community import community_agent_updater as upd

    async def fetch(_row):
        return template, template.source_dir, {"slug": "uptpl", "version": template.version}

    async def go():
        with patch.object(upd, "_fetch_new", new=fetch):
            p = t._patches()
            with p[0], p[1], p[2], p[3]:
                return await upd.plan(t.AGENT, t.ADMIN_SUB, "admin")
    return asyncio.run(go())


def test_an_unedited_persona_becomes_two_parts_at_its_first_update(up, tmp_path):
    report = up._apply(up._v2(tmp_path))
    with get_conn() as conn:
        assert {r["by_sub"] for r in conn.execute(
            "SELECT by_sub FROM agent_community_personas WHERE agent=%s", (up.AGENT,)).fetchall()} == {up.ADMIN_SUB}
    assert db_personas.current(up.AGENT)["text"] == "# P v2"
    assert _own(up) == ""
    assert "the community's text of the persona" in report["replaced"]
    assert _persona(up.AGENT) == "# P v2"
    assert _rows(up) == [{"version": "1.0.0", "text": "# P v1", "why": "install"},
                         {"version": "2.0.0", "text": "# P v2", "why": "update"}]


def test_a_changed_persona_keeps_only_what_its_managers_wrote(up, tmp_path):
    _installed_in_history(up)
    _write_own(up, "# P v1\n\nSign as the desk.\n")
    report = up._apply(up._v2(tmp_path))
    assert _own(up) == "Sign as the desk.\n"
    assert _persona(up.AGENT).startswith("# P v2") and _persona(up.AGENT).endswith("\n\nSign as the desk.\n")
    # The persona stands under "Will be updated:" for no file its managers changed.
    assert "the community's text of the persona" not in report["replaced"]
    assert [c for c in _kept_commits(up)]


def test_a_blank_installed_text_adds_no_row_and_the_update_ends(up_blank, tmp_path):
    """A blank text is no earlier community text: no row for it, and the
    first update to a version with a persona ends with two parts."""
    from storage.agents import agent_store
    record = agent_store.get_community_template_data(up_blank.AGENT)
    assert _own(up_blank) == "" and record["baseline"]["persona"] == db_personas.sha256("")
    up_blank._apply(up_blank._v2(tmp_path))
    assert _rows(up_blank) == [{"version": "2.0.0", "text": "# P v2", "why": "update"}]
    assert agent_store.get_community_template_data(up_blank.AGENT)["version"] == "2.0.0"
    assert _persona(up_blank.AGENT) == "# P v2"


def test_a_persona_its_managers_only_cut_is_not_called_unchanged(up_three, tmp_path):
    """A manager deleted one item of the proven text: the update brings it
    back in the community's part, so the persona does not stand under
    "Will be updated:"; what leaves their file is shown."""
    _installed_in_history(up_three)
    _write_own(up_three, "# P v1\n\nSign as the desk.\n")
    plan = _plan(up_three, up_three._v2(tmp_path))
    assert "the community's text of the persona" not in plan["replaced"]
    assert plan["persona"]["own_diff"] == [
        {"kind": "removed", "lines": ["# P v1", "", "Sign as the desk."]}]
    up_three._apply(up_three._v2(tmp_path, sub="v2b"))
    assert _own(up_three) == "" and _persona(up_three.AGENT) == "# P v2"


@pytest.mark.parametrize("kind", ["unchanged, same text", "unchanged, new text", "changed", "two parts"])
def test_the_plan_says_when_agent_md_is_the_proven_installed_text(up, tmp_path, kind):
    """``own_unchanged``: agent.md is the text the agent was installed from,
    proven, whatever the community's text does in the new version."""
    if kind == "changed":
        _installed_in_history(up)
        _write_own(up, "# P v1\n\nSign as the desk.\n")
    if kind == "two parts":
        _two_parts_at_2(up, tmp_path)
    new = {"unchanged, same text": ("2.0.0", "# P v1"), "unchanged, new text": ("2.0.0", "# P v2"),
           "changed": ("2.0.0", "# P v2"), "two parts": ("3.0.0", "# P v3")}[kind]
    block = _plan(up, _version(up, tmp_path, *new))["persona"]
    assert block["own_unchanged"] is (kind in ("unchanged, same text", "unchanged, new text"))
    if kind == "unchanged, same text":
        assert block["diff"] == [] and block["own_diff"]


def test_without_a_proven_text_the_new_text_is_compared(up, tmp_path):
    """No place holds the installed text: the new text is compared. An item
    the new text holds leaves; an item the community changed since stays as
    the managers' own."""
    _write_own(up, "# P v1\n\n# P v2\n\nSign as the desk.\n")
    up._apply(up._v2(tmp_path))
    assert _own(up) == "# P v1\n\nSign as the desk.\n"
    assert db_personas.current(up.AGENT)["text"] == "# P v2"
    assert _rows(up) == [{"version": "2.0.0", "text": "# P v2", "why": "update"}]


def test_an_agent_whose_persona_a_2_0_update_kept_moves_with_the_stored_text(up, tmp_path):
    """A 2.0 update to 1.5.0 kept the edited persona and stored the new text
    beside it: that text is the proven one, the difference runs from it, and
    it is the earlier row. The older text inside agent.md is unknown, so its
    paragraphs stay."""
    from storage.agents import agent_store
    record = agent_store.get_community_template_data(up.AGENT)
    record["version"] = "1.5.0"
    record["baseline"]["persona"] = db_personas.sha256("# P v1.5")
    agent_store.set_community_template_data(up.AGENT, record)
    stored = up._agent_dir() / "config" / "community" / "1.5.0" / "agent.md"
    stored.parent.mkdir(parents=True)
    stored.write_text("# P v1.5", encoding="utf-8")
    _write_own(up, "# P v1\n\nSign as the desk.\n")
    plan = _plan(up, up._v2(tmp_path))
    assert plan["persona"]["diff"] == [{"kind": "removed", "lines": ["# P v1.5"]}, {"kind": "added", "lines": ["# P v2"]}]
    up._apply(up._v2(tmp_path, sub="v2b"))
    assert _rows(up) == [{"version": "1.5.0", "text": "# P v1.5", "why": "install"},
                         {"version": "2.0.0", "text": "# P v2", "why": "update"}]
    assert _own(up) == "# P v1\n\nSign as the desk.\n"


def test_the_new_text_is_compared_beside_the_proven_one(up, tmp_path):
    """An ``agent.md`` equal to the new text ends empty though the installed
    text is proven: an item the new text holds leaves too, since the
    community's part says it."""
    _installed_in_history(up)
    _write_own(up, "# P v2")
    up._apply(up._v2(tmp_path))
    assert _own(up) == "" and _persona(up.AGENT) == "# P v2"


def test_the_installed_text_is_proven_by_its_hash(up, tmp_path, monkeypatch):
    """Four places, in order; a text proves itself by its hash wherever it
    was found; the history is read by ``agent.md``'s own log."""
    from types import SimpleNamespace

    from services.community import community_persona
    from services.infra import git_writer
    config_dir = up._agent_dir() / "config"
    run = SimpleNamespace(agent=up.AGENT, agent_dir=up._agent_dir(), new=up._v2(tmp_path),
                          old_data=agent_store.get_community_template_data(up.AGENT),
                          baseline={"persona": db_personas.sha256("# P v1")})
    own = community_persona.read_own(up.AGENT)
    assert community_persona.installed_text(run, own) == "# P v1"                 # the file itself
    _installed_in_history(up)
    _write_own(up, "a manager's edit")                                              # committed: later trees hold it
    git_writer.commit_paths(config_dir, [config_dir / "agent.md"], "A manager's edit")
    for n in range(60):                                                             # the folder's newer commits
        (config_dir / "notes.md").write_text(f"note {n}", encoding="utf-8")
        git_writer.commit_paths(config_dir, [config_dir / "notes.md"], f"note {n}")
    _write_own(up, "edited")
    own = community_persona.read_own(up.AGENT)
    assert community_persona.installed_text(run, own) == "# P v1"                 # the file's own log
    monkeypatch.setattr(community_persona, "INSTALLED_PLACES", tuple(
        p for p in community_persona.INSTALLED_PLACES if p is not community_persona._from_history))
    assert community_persona.installed_text(run, own) is None
    stored = config_dir / "community" / "1.0.0" / "agent.md"
    stored.parent.mkdir(parents=True)
    stored.write_text("# P v1 other", encoding="utf-8")
    assert community_persona.installed_text(run, own) is None                     # another hash: not used
    stored.write_text("# P v1", encoding="utf-8")
    assert community_persona.installed_text(run, own) == "# P v1"                 # the stored copy
    assert community_persona.installed_text(SimpleNamespace(**{**vars(run), "baseline": {}}), own) is None
    stored.unlink()
    outside = config_dir / "x" / "agent.md"
    outside.parent.mkdir()
    outside.write_text("# P v1", encoding="utf-8")
    climbs = SimpleNamespace(**{**vars(run), "old_data": {**run.old_data, "version": "../x"}})
    assert community_persona.installed_text(climbs, own) is None                  # never above the stored copies


def test_a_plan_writes_nothing(up, tmp_path):
    """Opening the dialog writes nothing: no row, no file, no commit."""
    _installed_in_history(up)
    _write_own(up, "# P v1\n\nSign as the desk.\n")
    plan = _plan(up, up._v2(tmp_path))
    assert plan["persona"]["sha256"] == db_personas.sha256("# P v2")
    assert _own(up) == "# P v1\n\nSign as the desk.\n" and _rows(up) == [] and _kept_commits(up) == []


def test_the_dialogs_difference_runs_from_the_proven_text(up, tmp_path):
    _write_own(up, "# P v1\n\nSign as the desk.\n")
    assert _plan(up, up._v2(tmp_path))["persona"]["diff"] == []                   # no proof, no difference
    _write_own(up, "# P v1")
    _installed_in_history(up)
    _write_own(up, "# P v1\n\nSign as the desk.\n")
    assert _plan(up, up._v2(tmp_path, sub="v2b"))["persona"]["diff"] == [
        {"kind": "removed", "lines": ["# P v1"]}, {"kind": "added", "lines": ["# P v2"]}]


def test_the_plan_shows_the_difference_of_the_community_part(up, tmp_path):
    _two_parts_at_2(up, tmp_path)
    block = _plan(up, _version(up, tmp_path, "3.0.0", "# P v3"))["persona"]
    assert block["version"] == "3.0.0" and block["sha256"] == db_personas.sha256("# P v3")
    assert block["diff"] == [{"kind": "removed", "lines": ["# P v2"]}, {"kind": "added", "lines": ["# P v3"]}]
    assert set(block) == {"version", "sha256", "diff", "own_diff", "own_unchanged"} and block["own_diff"] == []
    assert db_personas.current(up.AGENT)["text"] == "# P v2"


def test_the_move_writes_only_after_the_history_holds_agent_md(up, tmp_path, monkeypatch):
    """The commit must hold exactly the bytes read: one that holds others
    (the file changed between the read and the commit) stops the write as
    no commit does."""
    from services.community import community_persona
    from services.infra import git_writer
    _write_own(up, "# P v1\n\nSign as the desk.\n")
    monkeypatch.setattr(git_writer, "file_at", lambda *_a: b"other bytes\n")
    report = up._apply(_version(up, tmp_path, "2.0.0", "# P v1"))
    assert _own(up) == "# P v1\n\nSign as the desk.\n"
    assert report["notes"] == [community_persona.HISTORY_NOT_SAVED]


def test_a_history_that_cannot_be_saved_still_moves_the_community_text(up, tmp_path, monkeypatch):
    """The commit never lands (a folder behind an operator's link): two
    parts all the same, the file as it was. An untouched file is a copy of
    the installed text, read once, and the next update gives no line of it
    to the managers."""
    from services.community import community_persona
    from services.infra import git_writer
    monkeypatch.setattr(git_writer, "file_at", lambda *_a: None)
    report = up._apply(up._v2(tmp_path))
    assert report["notes"] == [community_persona.HISTORY_NOT_SAVED] and _own(up) == "# P v1"
    assert db_personas.current(up.AGENT)["text"] == "# P v2" and _persona(up.AGENT) == "# P v2"
    up._apply(_version(up, tmp_path, "3.0.0", "# P v3"))
    assert _own(up) == "# P v1" and _persona(up.AGENT) == "# P v3"


def test_a_write_of_agent_md_that_fails_ends_the_update_with_a_note(up, tmp_path, monkeypatch):
    """The version and both parts are in when agent.md cannot be written:
    the update ends with one note, and the file holds the community's text."""
    from services.community import community_persona
    from storage.agents import agent_store

    def refuse(_agent, _text):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(community_persona, "write_own", refuse)
    _installed_in_history(up)
    _write_own(up, "# P v1\n\nSign as the desk.\n")
    report = up._apply(up._v2(tmp_path))
    assert report["notes"] == [community_persona.OWN_NOT_WRITTEN]
    assert agent_store.get_community_template_data(up.AGENT)["version"] == "2.0.0"
    assert [r["why"] for r in _rows(up)] == ["install", "update"]
    assert _own(up) == "# P v1\n\nSign as the desk.\n"


def test_agent_md_changed_during_the_update_is_left(up, tmp_path, monkeypatch):
    from services.community import community_persona
    real = agent_store.move_template_version

    def moved(slug, data, version, rows, by_sub=""):
        real(slug, data, version, rows, by_sub)
        _write_own(up, "# P v1\n\nA line written meanwhile.\n")
    monkeypatch.setattr(agent_store, "move_template_version", moved)
    report = up._apply(up._v2(tmp_path))
    assert _own(up) == "# P v1\n\nA line written meanwhile.\n"
    assert report["notes"] == [community_persona.OWN_CHANGED_DURING]
    assert db_personas.current(up.AGENT)["text"] == "# P v2"


def test_a_link_is_never_written_and_nothing_is_stored_beside_it(up, tmp_path):
    from services.community import community_persona
    outside = tmp_path / "outside.md"
    outside.write_text("HOST", encoding="utf-8")
    path = up._agent_dir() / "config" / "agent.md"
    path.unlink()
    path.symlink_to(outside)
    report = up._apply(up._v2(tmp_path))
    assert report["notes"] == [community_persona.OWN_NOT_PLAIN]
    assert path.is_symlink() and outside.read_text(encoding="utf-8") == "HOST"
    assert db_personas.current(up.AGENT) is None and _rows(up) == []
    assert not (up._agent_dir() / "config" / "community" / "2.0.0" / "agent.md").exists()


def test_an_agent_md_that_is_not_plain_text_stays_whole(up, tmp_path):
    from services.community import community_persona
    path = up._agent_dir() / "config" / "agent.md"
    path.write_bytes(b"\xff\xfe# P v1")
    report = up._apply(up._v2(tmp_path))
    assert report["notes"] == [community_persona.OWN_NOT_PLAIN]
    assert path.read_bytes() == b"\xff\xfe# P v1" and db_personas.current(up.AGENT) is None


def test_the_persona_is_never_a_kept_piece(up, tmp_path):
    _write_own(up, "# mine")
    report = up._apply(up._v2(tmp_path))
    assert not [k for k in report["kept"] if "persona" in k["what"]]
    assert not (up._agent_dir() / "config" / "community" / "2.0.0" / "agent.md").exists()


def test_a_missing_agent_md_on_a_whole_agent_becomes_two_parts(up, tmp_path):
    (up._agent_dir() / "config" / "agent.md").unlink()
    up._apply(up._v2(tmp_path))
    assert [r["why"] for r in _rows(up)] == ["update"]
    assert db_personas.current(up.AGENT)["text"] == "# P v2"
    assert not (up._agent_dir() / "config" / "agent.md").exists()


def test_an_agent_installed_before_updates_moves_compared_with_the_new_text(up, tmp_path):
    data = agent_store.get_community_template_data(up.AGENT)
    data.pop("baseline", None)
    agent_store.set_community_template_data(up.AGENT, data)
    up._apply(_version(up, tmp_path, "2.0.0", "# P v1\n\nMore.\n"))
    assert _own(up) == "" and db_personas.current(up.AGENT)["text"] == "# P v1\n\nMore.\n"


def test_an_agent_md_equal_to_the_new_text_becomes_two_parts(up, tmp_path):
    _write_own(up, "# P v2")
    report = up._apply(up._v2(tmp_path))
    assert [r["text"] for r in _rows(up)] == ["# P v2"]
    assert _own(up) == "" and _persona(up.AGENT) == "# P v2"
    assert "the community's text of the persona" not in report["replaced"]


@pytest.mark.parametrize("start", ["two parts", "whole"])
def test_an_update_whose_persona_did_not_change_adds_no_community_row(up, tmp_path, start):
    """Ten such updates would push out the earlier texts the prompt reads: an
    unchanged persona adds no row in two parts, and one row (not two) when a
    whole agent becomes two parts."""
    if start == "two parts":
        _two_parts_at_2(up, tmp_path)
        before = _rows(up)
        up._apply(_version(up, tmp_path, "3.0.0", "# P v2"))
        assert _rows(up) == before
    else:
        up._apply(_version(up, tmp_path, "3.0.0", "# P v1"))
        assert [r["text"] for r in _rows(up)] == ["# P v1"]
        assert _own(up) == ""


def test_the_first_updates_transaction_writes_both_rows_or_none(up, tmp_path, monkeypatch):
    real = db_personas.put
    calls = []

    def put(conn, agent, **kw):
        calls.append(kw["why"])
        if kw["why"] == "install":
            assert kw["expected_sha"] == db_personas.sha256("# P v1")
        if len(calls) == 2:
            raise RuntimeError("the second row")
        return real(conn, agent, **kw)
    monkeypatch.setattr(db_personas, "put", put)
    with pytest.raises(RuntimeError):
        up._apply(up._v2(tmp_path))
    assert calls == ["install", "update"]
    assert _rows(up) == [] and agent_store.get_agent(up.AGENT)["community_template_version"] == "1.0.0"
    assert (agent_store.get_community_template_data(up.AGENT) or {})["version"] == "1.0.0"
    assert _own(up) == "# P v1"


def test_the_persona_row_moves_with_the_record_and_the_version(up, tmp_path, monkeypatch):
    from services.community import community_checks

    def broken(_run, _data):
        raise RuntimeError("a later layer")
    monkeypatch.setattr(community_checks, "layer", broken)
    with pytest.raises(RuntimeError):
        up._apply(up._v2(tmp_path))
    assert _rows(up) == [] and _own(up) == "# P v1"
    assert agent_store.get_agent(up.AGENT)["community_template_version"] == "1.0.0"
    assert _persona(up.AGENT) == "# P v1"


def test_an_update_takes_the_text_its_dialog_showed(up, tmp_path):
    from fastapi import HTTPException
    shown = _plan(up, up._v2(tmp_path))["persona"]["sha256"]
    changed = up._v2(tmp_path, sub="v2-changed", persona="# P v2, changed after the plan")
    with pytest.raises(HTTPException) as e:
        _run_apply(up, changed, sha=shown)
    assert e.value.status_code == 409 and e.value.detail == "The catalog changed since you looked. Look again."
    assert _rows(up) == [] and _own(up) == "# P v1"
    assert agent_store.get_agent(up.AGENT)["community_template_version"] == "1.0.0"
    _out, status = _run_apply(up, up._v2(tmp_path, sub="v2-again"), sha=shown)
    assert status["status"] == "done" and db_personas.current(up.AGENT)["text"] == "# P v2"


def test_an_update_of_an_agent_in_two_parts_never_writes_agent_md(up, tmp_path):
    """Its own lines, and a copy of the community's text at its head that a
    chat from before the update wrote back: both stay. The prompt reads the
    copy once."""
    _two_parts_at_2(up, tmp_path)
    for text in ("Always sign as the desk.\n", "# P v2\n\nAlways sign.\n", "# P v1\n\nAnswer in Greek.\n"):
        _write_own(up, text)
        version = f"{3 + len(_rows(up))}.0.0"
        report = up._apply(_version(up, tmp_path, version, f"# P {version}"))
        assert _own(up) == text and report.get("notes", []) == []
        assert _persona(up.AGENT).startswith(f"# P {version}")
    assert _persona(up.AGENT).endswith("\n\nAnswer in Greek.\n")


def test_a_blank_new_persona_changes_nothing(up, tmp_path):
    from services.community import community_persona
    report = up._apply(_version(up, tmp_path, "2.0.0", "  \n"))
    assert report["notes"] == [community_persona.NO_PERSONA]
    assert _rows(up) == [] and _own(up) == "# P v1"


def test_a_stored_agent_md_is_never_taken(up, tmp_path):
    """The persona takes the community's text by an update alone, never
    from the folder of stored new versions, which a session writes."""
    from fastapi import HTTPException

    from services.community import community_agent_updater as upd
    stored = up._agent_dir() / "config" / "community" / "2.0.0" / "agent.md"
    stored.parent.mkdir(parents=True)
    stored.write_text("# from a session", encoding="utf-8")
    p = up._patches()
    with p[0], p[1], p[2], p[3], pytest.raises(HTTPException) as e:
        asyncio.run(upd.take(up.AGENT, "config/community/2.0.0/agent.md", up.ADMIN_SUB, "admin"))
    assert e.value.status_code == 400 and _own(up) == "# P v1"


def test_the_rollback_finds_agent_md_by_its_commits_subject(up, tmp_path):
    """The upgrade guide's rollback: after a first update the history holds
    one commit by the kept subject, with the persona as it was, and the
    revert to it puts that file back. The upgrade guide names that subject
    (its own check is a release test)."""
    from services.infra import git_writer
    up._apply(up._v2(tmp_path))
    config_dir = up._agent_dir() / "config"
    kept = _kept_commits(up)
    assert len(kept) == 1 and git_writer.file_at(config_dir, kept[0]["sha"], "agent.md") == b"# P v1"
    assert _own(up) == ""
    git_writer.revert_file_to(config_dir, kept[0]["sha"], config_dir / "agent.md")
    assert _own(up) == "# P v1"


def test_the_rollback_finds_the_kept_commit_when_agent_md_was_already_in_the_history(up, tmp_path):
    """``agent.md`` committed as it is before the update: the keep commit
    changes no file, so a log of ``agent.md`` alone leaves it out. The guide
    lists the whole config history, where it is."""
    from services.community import community_persona
    from services.infra import git_writer
    config_dir = up._agent_dir() / "config"
    git_writer.commit_paths(config_dir, [config_dir / "agent.md"], "A manager's edit")
    up._apply(up._v2(tmp_path))
    kept = _kept_commits(up)
    assert len(kept) == 1 and git_writer.file_at(config_dir, kept[0]["sha"], "agent.md") == b"# P v1"
    assert not [c for c in git_writer.log(config_dir, path="agent.md")
                if c["subject"] == community_persona.KEPT_COMMIT]


# ── the tool's words (``OTO_PERSONA_PARTS``) ────────────────────────────────


def test_the_tool_learns_whether_its_agent_has_a_community_part(temp_db, agents_root, monkeypatch):
    from services.community import community_persona
    _catalog_agent(agents_root, own="")
    _catalog_agent(agents_root, own=COMMUNITY, community=None, slug="whole-agent")
    agent_store.create_agent("own-agent", "Own")
    assert community_persona.parts_word(AGENT) == "two"
    assert community_persona.parts_word("whole-agent") == ""

    reads: list[str] = []
    monkeypatch.setattr(db_personas, "has_community_part", reads.append)
    assert community_persona.parts_word("own-agent") == "" and reads == []   # no read for it
    # A read that fails gives the words of a whole persona, the safe ones.
    monkeypatch.setattr(db_personas, "has_community_part", lambda _a: 1 / 0)
    assert community_persona.parts_word(AGENT) == ""


def test_each_session_builder_passes_the_word_read_off_the_event_loop():
    """``build_oto_env`` reads nothing: its five callers pass the word, each
    read off the event loop (a worker thread, or the builders' own
    credential environment for a spawn)."""
    callers = sorted(path.relative_to(PROXY).as_posix() for path in PROXY.rglob("*.py")
                     if "tests" not in path.parts and "venv" not in path.parts
                     and "build_oto_env(" in path.read_text(encoding="utf-8")
                     and path.name != "oto_env.py")
    assert callers == ["core/config/config_builder.py", "core/config/task_config_builder.py",
                       "core/sandbox/env_builder.py", "services/scheduler/wake_session.py",
                       "services/scripts/runner.py"]
    src = {c: (PROXY / c).read_text(encoding="utf-8") for c in callers}
    for c in ("core/config/config_builder.py", "core/config/task_config_builder.py"):
        assert "await asyncio.to_thread(community_persona.parts_word, agent_name)" in src[c], c
        assert "persona_parts=persona_parts," in src[c], c
    assert "persona_parts=community_persona.parts_word(agent)," in src["services/scheduler/wake_session.py"]
    assert "await asyncio.to_thread(\n        functools.partial(\n            _wake_credential_env," in \
        src["services/scheduler/wake_session.py"]
    assert "persona_parts=community_persona.parts_word(spec.agent)," in src["services/scripts/runner.py"]
    assert "await asyncio.to_thread(compute_frame, spec)" in src["services/scripts/runner.py"]
    # Its def alone: every call goes through that worker thread.
    assert src["services/scripts/runner.py"].count("compute_frame(") == 1
    assert src["services/scripts/runner.py"].count("_build_sandbox(") == 2
    env = src["core/sandbox/env_builder.py"]
    assert 'persona_parts=(credential_env or {}).get("OTO_PERSONA_PARTS", ""),' in env
    assert "parts_word" not in env


TODAY_PERSONA_BULLET = (
    "- The persona is `/config/agent.md` (loaded first in every session) — this agent's role and soul: its job, "
    "working style, standards and judgment. When this user tells you WHO this agent should be")


@pytest.mark.parametrize("scope,scopes", [("user", ("user", "agent")), ("user", ("user",)), ("agent", ("agent",))])
def test_the_path_prompt_names_the_own_part_of_an_agent_in_two_parts(temp_db, agents_root, monkeypatch,
                                                                      scope, scopes):
    """The folder map and the persona bullet: an agent in two parts reads
    where its own part is; any other agent reads today's sentences. The
    builder's word in the security context decides: no table is read."""
    from auth.path_policy import SecurityContext, build_permission_context
    _catalog_agent(agents_root, own="")
    _catalog_agent(agents_root, own=COMMUNITY, community=None, slug="whole-agent")
    monkeypatch.setattr(db_personas, "community_texts", lambda _a: 1 / 0)
    today_row = ("Holds `agent.md` (the persona) and `context/`" if scope == "agent"
                 else "Holds `agent.md` (the agent persona) and `context/`")
    texts = {}
    for slug in (AGENT, "whole-agent"):
        ctx = SecurityContext(
            role="manager", username="alice", agent=slug, is_admin_agent=False,
            display_name="Alice", email="alice@example.com", session_scope=scope, config_visible=True,
            available_scopes=scopes, persona_parts="two" if slug == AGENT else "")
        texts[slug] = build_permission_context(ctx, assigned_mcp_names=("agent-config-mcp",),
                                               execution_path="claude-code-cli")
    assert today_row in texts["whole-agent"] and TODAY_PERSONA_BULLET in texts["whole-agent"]
    two = texts[AGENT]
    assert today_row not in two and TODAY_PERSONA_BULLET not in two
    assert ("Holds `agent.md` (this agent's own instructions, read after the community's part of its "
            "persona) and `context/`") in two
    assert ("- This agent's persona has two parts. The community's part comes first and only an update "
            "changes it. This agent's own instructions are `/config/agent.md`, read after it, and they win: "
            "write there what a manager asks for, never a copy of the community's part. When this user tells "
            "you WHO this agent should be") in two

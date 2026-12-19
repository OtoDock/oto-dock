"""Unit tests for display-mcp's html-less re-display file resolution.

`_artifact_read_candidates` / `_read_artifact_file` power the cheap
iteration flow: the agent Edits the saved artifact file, then calls
display_ui with ONLY save_path — the MCP re-reads the file in its own
namespace and forwards the content. Pure functions (env + path in,
candidates/content out), imported directly like the resize helpers.
"""

from __future__ import annotations

import sys

import pytest

from tests._paths import CUSTOM_MCPS

MCP_DIR = CUSTOM_MCPS / "display-mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import display_server as d


@pytest.fixture()
def satellite_agent_scope(monkeypatch, tmp_path):
    """Remote-machine agent-scope session: OTO_WORKSPACE_DIR is
    machine-absolute `<agent_root>/workspace`."""
    ws = tmp_path / "agents" / "demo" / "workspace"
    ws.mkdir(parents=True)
    monkeypatch.setenv("OTO_WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("OTO_USERNAME", "")
    return ws


@pytest.fixture()
def satellite_user_scope(monkeypatch, tmp_path):
    """Remote-machine user-scope session: OTO_WORKSPACE_DIR is
    `<agent_root>/users/<u>/workspace`."""
    root = tmp_path / "agents" / "demo"
    ws = root / "users" / "alice" / "workspace"
    ws.mkdir(parents=True)
    monkeypatch.setenv("OTO_WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("OTO_USERNAME", "alice")
    return root


class TestCandidates:
    def test_relative_joins_workspace(self, satellite_agent_scope):
        cands = d._artifact_read_candidates("games/board.html")
        assert str(satellite_agent_scope / "games" / "board.html") in cands

    def test_relative_gets_html_suffix_fallback(self, satellite_agent_scope):
        cands = d._artifact_read_candidates("games/board")
        assert str(satellite_agent_scope / "games" / "board") in cands
        assert str(satellite_agent_scope / "games" / "board.html") in cands

    @pytest.mark.parametrize("path", [
        "/workspace/board.html", "/users/alice/workspace/generated-ui/x.html", "/home/dave/x.html"])
    def test_an_absolute_path_is_opened_as_it_came(self, satellite_user_scope, path):
        """On a paired computer it is the platform's answer, in the sandbox
        it is mounted: no other place is tried."""
        assert d._artifact_read_candidates(path) == [path]
        assert d._artifact_read_candidates(path[:-5]) == [path[:-5], path]

    def test_a_folder_has_no_second_name(self, satellite_agent_scope):
        folder = satellite_agent_scope / "games"
        folder.mkdir()
        assert d._artifact_read_candidates("games") == [str(folder)]
        assert d._artifact_read_candidates(str(folder)) == [str(folder)]
        assert d._artifact_read_candidates("game") == [str(satellite_agent_scope / n) for n in ("game", "game.html")]

    def test_unknown_env_yields_only_as_is(self, monkeypatch):
        monkeypatch.setenv("OTO_WORKSPACE_DIR", "")
        monkeypatch.setenv("OTO_USERNAME", "")
        assert d._artifact_read_candidates("/workspace/x.html") == ["/workspace/x.html"]
        assert d._artifact_read_candidates("rel/x.html") == []


class TestReadArtifactFile:
    def test_reads_existing_file(self, satellite_agent_scope):
        f = satellite_agent_scope / "generated-ui" / "chart.html"
        f.parent.mkdir()
        f.write_text("<div>hi</div>", "utf-8")
        html, err = d._read_artifact_file("generated-ui/chart.html")
        assert err == ""
        assert html == "<div>hi</div>"

    def test_reads_the_computers_own_form_alone(self, satellite_agent_scope):
        f = satellite_agent_scope / "games" / "board.html"
        f.parent.mkdir()
        f.write_text("<b>board</b>", "utf-8")
        assert d._read_artifact_file(str(f)) == ("<b>board</b>", "")
        assert d._read_artifact_file("/workspace/games/board.html")[0] is None

    def test_missing_file_errors_with_guidance(self, satellite_agent_scope):
        html, err = d._read_artifact_file("nope/missing.html")
        assert html is None
        assert "no artifact file found" in err
        assert "pass 'html'" in err

    def test_empty_file_errors(self, satellite_agent_scope):
        f = satellite_agent_scope / "empty.html"
        f.write_text("   \n", "utf-8")
        html, err = d._read_artifact_file("empty.html")
        assert html is None
        assert "empty" in err

    def test_oversized_file_errors(self, satellite_agent_scope):
        f = satellite_agent_scope / "big.html"
        f.write_bytes(b"x" * (d.MAX_UI_HTML_BYTES + 1))
        html, err = d._read_artifact_file("big.html")
        assert html is None
        assert "2MB" in err

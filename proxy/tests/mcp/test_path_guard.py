"""The media tools' save-path guard: one reference (``mcps/_shared/path_guard.py``)
and a byte copy as ``_path_guard.py`` in each tool that saves a file it made.

The guard is a courtesy that keeps a made file under the workspace; the
platform judges a declared path argument before the tool sees it.
"""

from __future__ import annotations

import importlib.util
import os

import pytest

from tests._paths import CUSTOM_MCPS, REPO_ROOT

REFERENCE = REPO_ROOT / "mcps" / "_shared" / "path_guard.py"
TOOLS = ("image-gen-mcp", "video-gen-mcp", "music-gen-mcp", "tts-mcp", "image-search-mcp")


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("path_guard_reference", REFERENCE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("tool", TOOLS)
def test_each_tool_carries_the_reference_copy(tool):
    assert (CUSTOM_MCPS / tool / "_path_guard.py").read_bytes() == REFERENCE.read_bytes(), (
        f"{tool}/_path_guard.py drifted from mcps/_shared/path_guard.py: copy it again")


def test_every_tool_with_a_copy_is_listed_here():
    assert {p.parent.name for p in CUSTOM_MCPS.glob("*/_path_guard.py")} == set(TOOLS)


@pytest.mark.parametrize(("given", "want"), [
    ("pic.png", "generated-assets/pic.png"),
    ("projects/2026/pic.png", "projects/2026/pic.png"),
    ("../../etc/pic.png", "generated-assets/pic.png"),
    ("./pic.png", "pic.png"),
])
def test_a_relative_name_lands_under_the_workspace(guard, tmp_path, given, want):
    assert guard.save_path(str(tmp_path), given, ext="png", prefix="p", root_name="ROOT") == str(tmp_path / want)
    assert (tmp_path / want).parent.is_dir()


def test_an_absolute_name_is_kept_under_the_workspace_and_moved_from_elsewhere(guard, tmp_path):
    inside = tmp_path / "sub" / "final.png"
    assert guard.save_path(str(tmp_path), str(inside), ext="png", prefix="p", root_name="ROOT") == str(inside)
    assert guard.save_path(str(tmp_path), "/etc/final.png", ext="png", prefix="p",
                           root_name="ROOT") == str(tmp_path / "generated-assets" / "final.png")


@pytest.mark.parametrize("given", [None, "", "..", ".", "/", "./", "<root>", "<root>/", "generated-assets/"])
def test_no_file_name_gets_one(guard, tmp_path, given):
    given = given.replace("<root>", str(tmp_path)) if given else given
    path = guard.save_path(str(tmp_path), given, ext="mp3", prefix="music", root_name="ROOT")
    folder, name = os.path.split(path)
    assert folder == str(tmp_path / "generated-assets")
    assert name.startswith("music_") and name.endswith(".mp3")


@pytest.mark.parametrize("given", ["sub/", "<root>/sub", "<root>/sub/"])
def test_a_folder_gets_a_file_in_it_never_its_own_path(guard, tmp_path, given):
    (tmp_path / "sub").mkdir()
    path = guard.save_path(str(tmp_path), given.replace("<root>", str(tmp_path)), ext="png", prefix="p",
                           root_name="ROOT")
    folder, name = os.path.split(path)
    assert not os.path.isdir(path)
    assert name.startswith("p_") and name.endswith(".png")
    assert folder == str(tmp_path / "sub")


def test_a_new_folder_named_with_a_slash_is_made_and_gets_a_file(guard, tmp_path):
    path = guard.save_path(str(tmp_path), "clips/2026/", ext="mp4", prefix="video", root_name="ROOT")
    assert os.path.dirname(path) == str(tmp_path / "clips" / "2026") and path.endswith(".mp4")


def test_several_files_of_one_call_each_get_a_name(guard, tmp_path):
    """A folder, or nothing given, gets a made-up name for each file. A file's
    own name is numbered, and one file keeps it as it is."""
    (tmp_path / "takes").mkdir()

    def paths(given, count):
        return guard.save_paths(str(tmp_path), given, count, ext="png", prefix="p", root_name="ROOT")
    for given, folder in (("pics/", "pics"), (str(tmp_path / "takes"), "takes"), (None, "generated-assets")):
        made = paths(given, 3)
        assert len(set(made)) == 3
        for path in made:
            assert os.path.dirname(path) == str(tmp_path / folder)
            assert os.path.basename(path).startswith("p_") and path.endswith(".png")
    assert paths("cat.png", 2) == [str(tmp_path / "generated-assets" / f"cat_{n}.png") for n in (1, 2)]
    assert paths("shoot/cat.png", 1) == [str(tmp_path / "shoot" / "cat.png")]


def test_the_tool_picks_its_folder(guard, tmp_path):
    assert guard.save_path(str(tmp_path), "", ext="jpg", prefix="saved", root_name="ROOT",
                           default_dir="images").startswith(str(tmp_path / "images" / "saved_"))


def test_a_missing_root_names_its_variable(guard):
    with pytest.raises(RuntimeError, match="IMAGE_SAVE_DIR"):
        guard.save_path("", "x.png", ext="png", prefix="p", root_name="IMAGE_SAVE_DIR")


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only folder")
def test_a_workspace_that_takes_no_write_refuses_before_a_paid_call(guard, tmp_path):
    assert guard.save_refusal(str(tmp_path)) is None
    assert guard.save_refusal(str(tmp_path / "gone")) == "Error: " + guard.SAVE_REFUSED
    tmp_path.chmod(0o500)
    try:
        assert guard.save_refusal(str(tmp_path)) == "Error: " + guard.SAVE_REFUSED
    finally:
        tmp_path.chmod(0o700)
    assert guard.save_refusal("") is None

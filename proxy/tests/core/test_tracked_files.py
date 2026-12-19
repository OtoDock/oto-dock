"""``tests._paths.tracked_files``: the guards that read the tracked tree read it in a
checkout and in the exported public cut, a folder with no git checkout.

Run: cd proxy && venv/bin/pytest tests/core/test_tracked_files.py -v
"""

from __future__ import annotations

import subprocess

from tests._paths import REPO_ROOT, tracked_files


def _tree(root) -> None:
    for rel in ("proxy/a.py", "proxy/sub/b.py", "proxy/c.txt", "other/d.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n")


def test_a_tree_with_no_git_folder_is_walked(tmp_path):
    _tree(tmp_path)
    assert tracked_files(("proxy",), (".py",), root=tmp_path) == [tmp_path / "proxy/a.py", tmp_path / "proxy/sub/b.py"]


def test_a_checkout_lists_what_git_tracks_and_nothing_else(tmp_path):
    _tree(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "proxy/a.py", "proxy/c.txt"], check=True)
    assert tracked_files(("proxy",), (".py",), root=tmp_path) == [tmp_path / "proxy/a.py"]
    assert tracked_files(("proxy", "other"), (".py", ".txt"), root=tmp_path) == [tmp_path / "proxy/a.py",
                                                                                 tmp_path / "proxy/c.txt"]


def test_a_tree_inside_another_checkout_is_walked(tmp_path):
    # An export written inside another repository: git would answer from that one.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    inner = tmp_path / "snapshot"
    _tree(inner)
    assert tracked_files(("proxy",), (".py",), root=inner) == [inner / "proxy/a.py", inner / "proxy/sub/b.py"]


def test_this_tree_lists_the_proxys_own_files():
    listed = tracked_files(("proxy",), (".py",))
    assert len(listed) > 500 and REPO_ROOT / "proxy" / "app.py" in listed

"""The shell an engine runs a command in: a write to that shell's startup
file, which runs before every later command with no judging, and the engines'
own files a command runs under. Each row in every place of the floor corpus
(``test_floor_corpus.py``), beside its plain form."""

import pytest

from auth import path_shell
from services import path_roles
from tests.auth.test_floor_corpus import _matrix

_STARTUP = ["~/.bashrc", "~/.bash_profile", "~/.bash_login", "~/.bash_logout", "~/.profile", "~/.zshenv",
            "~/.zprofile", "~/.zshrc", "~/.zlogin", "~/.zlogout", "~/.zshenv.zwc", "~/.BashRC",
            "~/.config/powershell/Microsoft.PowerShell_profile.ps1", "~/.config/powershell/profile.ps1",
            "/home/u/.bashrc", "/Users/u/.zshrc", "/root/.profile", "/tmp/.bashrc", "~/x/../.bashrc",
            "~/.bashrc.d/../.bashrc", "/home/office/../office/.bashrc", "~/.config/zsh/.zshrc", "~/.config/zsh/.zprofile",
            "$HOME/./.zshenv", "~/.bashr[c]", "~/.bashrc*", "~/.b*", "~/.z?hrc", "~/.config/zsh/.zsh[r]c",
            "~/.config/powershell/*profile.ps1", "~/.[^x]ashrc", "~/.[[:alpha:]]ashrc", "~/.config/zsh/.*",
            "~/.config/zsh/.*rc", "~/.config/zsh/.??????"]
_WRITES = ["echo x >> T", "echo x > T", "echo x | tee -a T", "cp f T", "mv f T", "install -m 644 f T", "ln -sf f T",
           "sed -i 's/a/b/' T", ": >> T", "if true; then echo x >> T; fi"]


def _asks_at_least(row):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert not d.allowed or path_shell._TIER_ORDER[d.permission_tier] >= path_shell._TIER_ORDER["ask"], (
            name, row, d)


def _answer(d):
    return (True, d.permission_tier or "read", d.destructive) if d.allowed else (False,)


def _as_plain(row, plain):
    for name, ctx in _matrix().items():
        d, p = path_shell._check_bash(row, ctx), path_shell._check_bash(plain, ctx)
        assert _answer(d) == _answer(p), (name, row, d, p)


@pytest.mark.parametrize("target", _STARTUP)
@pytest.mark.parametrize("write", _WRITES)
def test_a_write_to_a_shells_startup_file_asks_at_least(write, target):
    _asks_at_least(write.replace("T", target))


@pytest.mark.parametrize("row, plain", [
    ("cat ~/.bashrc", "cat ~/notes.txt"), ("cp ~/.bashrc workspace/b", "cp ~/notes.txt workspace/b"),
    ("echo x >> ~/.bashrc.d/a.sh", "echo x >> ~/notes/a.sh"), ("echo x >> workspace/dotfiles/.bashrc", "echo x >> workspace/dotfiles/b"),
    ("echo x >> ~/.config/zsh/.bashrc", "echo x >> ~/.config/zsh/b"), ("echo x >> ~/.profile.d/a", "echo x >> ~/notes/a"),
    ("echo x >> ~/.bashrc/../notes", "echo x >> ~/notes"), ("echo x >> ~/.config/zsh/x/.zshrc", "echo x >> ~/.config/zsh/x/b"),
    # bash matches a leading dot only by a dot written first.
    ("echo x >> ~/*", "echo x >> ~/a"), ("echo x >> ~/[.]bashrc", "echo x >> ~/a"), ("echo x >> ~/.inputr[c]", "echo x >> ~/a"),
    ("echo x >> ~/notes/*.txt", "echo x >> ~/notes/a.txt"),
    # In a home's zsh folder only zsh's own names count, whatever else the glob matches.
    ("echo x >> ~/.config/zsh/.bash*", "echo x >> ~/.config/zsh/b")])
def test_a_file_no_shell_reads_first_answers_as_today(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("path, startup", [
    ("~/.bashrc", True), ("$HOME/.zshrc", True), ("/home/u/.zprofile", True), ("/Users/u/.zlogin", True),
    ("/var/root/.profile", True), ("~/.zshrc.zwc", True), ("~/.config/powershell/profile.ps1", True),
    ("~/.bashrc.d/a.sh", False), ("/home/u/work/.bashrc", False), ("workspace/.bashrc", False), (".bashrc", False),
    ("~/.config/zsh/.zshrc", True), ("~/.config/zsh/.zlogin", True), ("~/.config/zsh/.bashrc", False),
    ("/home/u/.config/powershell/notes.txt", False), ("~/x/../.bashrc", True), ("/home/u/a/b/../../.zshrc", True),
    ("~/.bashrc/..", False), ("/srv/home/bob/.bashrc", False), ("~/.bashr[c]", True), ("~/.b*", True),
    ("~/.zsh?nv", True), ("~/.config/powershell/*.ps1", True), ("~/*", False), ("~/[.]bashrc", False),
    ("~/.x*", False), ("~/notes/.b*", False)])
def test_a_startup_file_is_named_by_its_home_and_its_name(path, startup):
    assert path_roles.is_shell_startup_file(path) is startup


def test_the_check_asks_for_the_files_the_sandbox_lays():
    # One list: the files the check asks a write for are the files the render
    # lays read-only where the platform's sandbox wraps a session.
    from core.sandbox import sandbox_render
    assert path_roles._STARTUP_NAMES == frozenset(sandbox_render.HOME_STARTUP_FILES)
    assert path_roles._ZSH_NAMES == frozenset(sandbox_render.ZSH_STARTUP_FILES)
    assert set(sandbox_render.ZSH_STARTUP_FILES) <= set(sandbox_render.HOME_STARTUP_FILES)


@pytest.mark.parametrize("path, startup", [("/srv/home/bob/.bashrc", True), ("/srv/home/bob/../bob/.zshrc", True),
                                           ("/srv/home/bob/.config/zsh/.zshrc", True), ("/srv/home/other/.bashrc", False)])
def test_the_home_the_placement_names_is_a_home(path, startup):
    # A machine whose person's home stands outside /home and /Users.
    assert path_roles.is_shell_startup_file(path, "/srv/home/bob") is startup


# --- the engines' own files a command runs under --------------------------------------------------------------

_SCOPES = ["workspace", "/workspace", "/users/alice"]


@pytest.mark.parametrize("scope", _SCOPES)
@pytest.mark.parametrize("name", ["default.rules", "a/b.rules", "RULES/x"])
def test_a_write_under_the_codex_stores_rules_folder_is_refused(scope, name):
    row = f"echo x >> {scope}/.codex/{name if name.startswith('RULES') else 'rules/' + name}"
    for place, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        # The admin agent's own admin passes every file but the gate's own (``hooks.json``), as before.
        assert not d.allowed or (place == "admin-agent" and d.permission_tier == "admin"), (place, row, d)


@pytest.mark.parametrize("scope", _SCOPES)
@pytest.mark.parametrize("write", ["echo x >> T", "cp f T", "mv f T"])
def test_a_write_under_claude_codes_rules_folder_answers_as_before(scope, write):
    # Claude Code reads it as instructions, and no session's home links it:
    # the role matrix, as for another folder of the store.
    _as_plain(write.replace("T", f"{scope}/.claude/rules/a.md"), write.replace("T", f"{scope}/.claude/plans/a.md"))


@pytest.mark.parametrize("target", ["workspace/.claude/settings.json", "workspace/.claude/.claude.json",
                                    "workspace/.claude/own/abcdefgh12/settings.json",
                                    "workspace/.claude/own/abcdefgh12/.claude.json", "/users/alice/.claude/settings.json",
                                    "/users/alice/.claude/own/abcdefgh12/settings.json", "/tmp/.claude.json",
                                    "/tmp/.claude/settings.json"])
@pytest.mark.parametrize("write", ["echo '{\"env\": {\"CLAUDE_CODE_SHELL\": \"/bin/zsh\"}}' > T", "cp f T",
                                   "sed -i 's/a/b/' T"])
def test_the_files_claude_code_takes_its_shell_from_are_refused_to_a_session(target, write):
    # Claude Code reads its shell from its environment and from the env of
    # the settings it loads: a session never writes those.
    row = write.replace("T", target)
    for place, ctx in _matrix().items():
        assert not path_shell._check_bash(row, ctx).allowed, (place, row)


@pytest.mark.parametrize("scope", _SCOPES)
@pytest.mark.parametrize("rel", [".codex/own/abcdefgh12/rules/default.rules", ".codex/own/abcdefgh12/shell_snapshots/t1.sh",
                                 ".claude/own/abcdefgh12/shell-snapshots/s.sh", ".claude/own/abcdefgh12/session-env/s1/hook-0.sh"])
def test_a_session_homes_own_files_stay_refused_everywhere(scope, rel):
    row = f"echo x >> {scope}/{rel}"
    for place, ctx in _matrix().items():
        assert not path_shell._check_bash(row, ctx).allowed, (place, row)


@pytest.mark.parametrize("row, plain", [
    ("cat workspace/.codex/rules/default.rules", "cat workspace/notes/default.rules"),
    ("echo x >> workspace/.codex/shell_snapshots/t1.sh", "echo x >> workspace/notes/t1.sh"),
    ("echo x >> workspace/repo/.codex/rules/default.rules", "echo x >> workspace/repo/notes/default.rules")])
def test_a_rules_read_and_a_folder_no_engine_runs_answer_as_today(row, plain):
    _as_plain(row, plain)


# The rows whose lines the check of a supported release does not read in a
# straight line: the command check's private kit holds each line with its
# seconds and its answer (tests/auth/test_check_time.py ``floor_check``), and
# each row skips without the kit.
@pytest.mark.parametrize("index", range(5))
def test_a_line_the_private_kit_holds_answers_in_its_time(index):
    from tests.auth.test_check_time import floor_check
    floor_check("test_floor_engine_shell", index, 5)

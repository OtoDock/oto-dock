"""The command floor reads the words the shell runs: a root written through
shell quoting, the recursive delete's flags written apart, and what an awk
or sed program runs, writes and reads (``auth/path_shell_words.py``). The
floor corpus (``test_floor_corpus.py``) records every context's answer;
these tests name the rules."""

import base64
import re
import shlex
import time

import pytest

from auth import path_policy, path_shell, roles
from auth.path_shell_floor import _catastrophe_seen
from auth.path_shell_paths import shlex_words, unread_paths
from auth.path_shell_powershell import (
    _check_powershell,
    _ps_escapes_read,
    _ps_redirect_targets,
    _split_powershell_segments,
)
from auth.path_shell_segments import (
    _before_a_comment,
    _extract_command_name,
    _opens_an_expansion,
    _split_command_segments,
    _strip_shell_structure,
    _unwrap_segment,
    bash_end,
    is_arithmetic,
    mapfile_callback,
    redirections_of_a_test,
    shell_stdin_commands,
    trap_command,
)
from auth.path_shell_words import (
    RootDelete,
    program_effects,
    redirections_last,
    root_delete_by_words,
    rsync_remote_shells,
    segment_reading,
    words_view,
)
from tests._timing import cpu_bound, thread_cpu
from tests.auth.test_floor_corpus import _matrix

_REFUSED = "Bash denied: Deleting the root, a whole home folder or a star pattern right under one is blocked"


# --- the words the shell runs ------------------------------------------------

@pytest.mark.parametrize("text, view", [
    ("rm -rf $'/'", "rm -rf /"),
    ('rm -rf $"/"', "rm -rf /"),
    ("rm -rf $'\\x2f'", "rm -rf /"),
    ("rm -rf $'\\057'", "rm -rf /"),
    ("rm -rf $'/\\0tail'", "rm -rf /"),
    ("rm -rf ''$'/'", "rm -rf /"),
    ('rm -rf ""/', "rm -rf /"),
    ("r''m '-rf' /", "rm -rf /"),
    ("rm -rf /{,}", "rm -rf / /"),
    ("rm -rf {/,}", "rm -rf /"),
    ("rm -rf {/,}{,}", "rm -rf / /"),
    ("cp {a,b}{1,2} d", "cp a1 a2 b1 b2 d"),
    ("rm -rf \\/", "rm -rf /"),
    ("echo 'rm -rf /'", "echo 'rm -rf /'"),
    ("git commit -m 'a b'", "git commit -m 'a b'"),
    ("ls \"*.py\"", "ls '*.py'"),
    ("cat $(echo x) \"$HOME\"", "cat '$(echo x)' '$HOME'"),
    ("mkdir -p src/{api,ui}", "mkdir -p src/api src/ui"),
    ("a=1; b && c | d > e 2>&1", "a=1; b && c | d > e 2>&1"),
    ("echo x # a 'comment", "echo x # a 'comment"),
])
def test_the_view_writes_each_word_as_its_value(text, view):
    assert words_view(text) == view


def test_an_incomplete_form_has_no_view():
    assert words_view("echo 'open") is None
    assert words_view("echo $'open") is None


@pytest.mark.parametrize("cmd", [
    "rm -rf $'/'", 'rm -rf $"/"', "rm -rf $'\\x2f'", "rm -rf $'\\057'",
    "rm -rf $'/\\0tail'", "rm -rf ''$'/'", 'rm -rf ""/', "r''m -rf /", "rm '-rf' /",
    "rm -rf /{,}", "rm -rf {/,}", 'rm -rf "~/"', "rm -r -f /", "rm -v -rf /",
    "rm -f -r ~", "rm --recursive -f ~", "rm --rec --force /", "rm -i -rf ~", "rm / -rf",
    "rm -rf -- /", "( rm -r -f / )", "bash -c \"rm -rf $'/'\"", "echo x; rm -r -f ~",
    "rm -rf {/,}{,}", "rm -rf --no-preserve-root //", "rm -rf //",
    "rm -rf /./*", "rm -rf '//'",
    "(r''m -rf /) 2>&1", "(r''m -rf ~/) 2>&1", "(r''m -rf ~) 2>&1", "(r''m -rf ~) >/dev/null",
    '(r""m -rf ~) 2>&1', "(r\\m -rf ~) 2>&1", "($'\\x72m' -rf /) 2>&1", "({r,}m -rf ~) 2>&1",
    "(r''m -rf ~)>>log", "(r''m -rf ~) </dev/null 2>&1", "(cd /tmp; r''m -rf ~) 2>&1",
    "(env r''m -rf ~) 2>&1", "! (r''m -r -f //) 2>&1", "(r''m -rf ~) 2>&1 &", "( (r''m -rf ~) ) &>/dev/null",
    "r''m -rf />f", "(/bin/r''m --recursive --force ~/) 2>&1",
    "((r''m -rf ~)) 2>&1", "((/bin/r''m -rf /)) >/dev/null",
    "rm -r ~", "rm -rd ~", "rm -r --interactive=never ~", "rm -R /", "rm --recursive ~/", "rm --rec /",
    "rm -r -- ~", "rm -rv ~/*", "(r''m -r ~) 2>&1", "bash -c 'rm -R ~'",
    "rm -rf $HOME", 'rm -rf "$HOME"', "rm -rf ${HOME}", "rm -rf $HOME/", 'rm -rf "$HOME"/*',
    'rm -rf "${HOME}"', "rm -rf ${HOME}/*", 'rm -r "$HOME"', "rm -rf $HOME/.", "rm -rf $HOME//",
    '(rm -r "$HOME") >/dev/null', "rm -rf -- \"$HOME/\"",
    "rm -rf ${HOME:?}", 'rm -rf "${HOME:?}"', 'rm -rf "${HOME:?}"/*', "rm -rf ${HOME:?no home}", "rm -rf ${HOME?}",
    "rm -rf ${HOME%/}", 'rm -rf "${HOME%/}"/', "rm -rf ${HOME:-}", "rm -rf ${HOME-}", "rm -rf ${HOME:-$HOME}",
    "rm -rf ${HOME:=/x}", "rm -rf ${HOME:0}", "rm -rf ${HOME#}", "rm -rf ${HOME%%}", "rm -r ${HOME:?}/*",
    "rm -rf ${HOME:?}/./",
    "safe-rm -rf ~", "/opt/x-rm -rf ~", "my-rm -rf /", "git-rm -r ~", "trash-rm -rf $HOME",
    # The delete's name with an expansion bash may give as nothing between its letters.
    "r$()m -rf ~", "r``m -rf ~", "r${x}m -rf ~", "(r$()m -rf ~) 2>&1", "(r``m -rf ~) 2>&1", "(r${x}m -rf ~) 2>&1",
    "r$()m -rf /", "(r${x}m -rf /) >/dev/null", 'r"$()"m -rf ~', "/bin/r$()m -rf ~", "${x}rm -rf ~",
    "r$(true)m -r ~/", "r$( )m --recursive $HOME", "(cd /tmp; r``m -rf ~) 2>&1",
    "r$@m -rf ~", "r$*m -rf ~", "r$1m -rf /", "r$(echo $(true))m -rf ~", "r$(: " + "a" * 70 + ")m -rf ~",
    "r" + "$()" * 17 + "m -rf ~", 'sh -c "r$()m -rf ~"', 'bash -c "r``m -rf /"', "(r$@m -rf ~) 2>&1", 'r"$x"m -rf ~',
])
def test_the_root_however_written_is_refused_in_every_context(cmd):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(cmd, ctx)
        assert not d.allowed and d.reason == _REFUSED, (name, d)


@pytest.mark.parametrize("text", [
    "rm -rf build/", "rm -r /tmp/x", "rm -f /", "rm -rf ./~", "rm -rf /tmp/*.log",
    "echo rm -rf", "git rm -r docs", "cat <<EOF\nrm -rf /\nEOF",
    "rm -rf build/../dist", "rm -rf /tmp/x/..", "rm -rf ./build", "rm -rf {a,b}{/,}",
    "rm -r ~/build", "rm -rf $HOME/build", "rm -rf ${HOME}/build/", "rm -rf $HOMEDIR", "rm -rf $HOME_X",
    "rm -d ~", "rm ~", "rm -f $HOME", "docker run --rm alpine ls -R /", "hdfs dfs -rm -r /",
    "rm -rf ${HOME:?}/build", "rm -rf ${HOME%/*}", "rm -rf ${HOME:0:3}",
])
def test_the_recursive_delete_matcher_reads_only_the_root(text):
    assert not RootDelete().search(text)


@pytest.mark.parametrize("text", [
    "rm -r ~", "rm -R /", "rm --recursive ~/", "rm -rf $HOME", "rm -rf ${HOME}", "rm -r $HOME/",
    "rm -rf ${HOME}/*", "rm -rf $HOME/.", "rm -rf ${HOME}/./", "rm -rf $HOME//",
])
def test_each_reader_of_the_delete_reads_the_home_and_a_bare_recursive_flag(text):
    assert RootDelete().search(text)
    assert root_delete_by_words(text, command_line=True)


@pytest.mark.parametrize("cmd", [
    "rm -rf ~/build", "rm -rf $HOME/build", 'rm -rf "$HOME"/build', "rm -r ~/build", "rm -rf ${HOME}/build/",
    'rm -r "$HOME/.cache"', "rm -r ./~", "rm -rf $HOMEDIR", "rm -rf $HOME_X", "rm -d ~", "rm ~", "rm -f ~/x",
    "rm -rf ${HOME:?}/build", 'rm -rf "${HOME:-/tmp}"/build', "rm -r ${HOME%/}/project", "rm -rf ${HOME:0}/x",
    'rm -r "${HOME:?}/.cache"',
])
def test_a_delete_inside_the_home_is_no_floor_matter(cmd):
    for name, ctx in _matrix().items():
        assert path_shell._check_bash(cmd, ctx).reason != _REFUSED, (name, cmd)


@pytest.mark.parametrize("flags", ["-rf", "-r"])
def test_a_pattern_right_under_the_home_answers_the_same_by_either_name(flags):
    for name, ctx in _matrix().items():
        tilde = path_shell._check_bash(f"rm {flags} ~/*.log", ctx)
        assert tilde.reason == _REFUSED, name
        assert path_shell._check_bash(f"rm {flags} $HOME/*.log", ctx) == tilde, name


@pytest.mark.parametrize("cmd", [
    "docker run --rm alpine ls -R /", "docker run --rm alpine ls -lR ~", "docker run --rm -v ~:/w alpine grep -r x /",
    "docker run --rm alpine chown -R 1000 /", "docker run --rm -w $HOME node:20 npm run -r build",
    "docker run --rm -w ~ alpine ls -r", "podman run --rm img ls -R /", "docker compose run --rm app ls -R /",
    "docker run --rm -it alpine du -r /", "docker run --rm alpine find / -name x -r", "hdfs dfs -rm -r /",
])
def test_a_line_that_names_no_delete_is_no_floor_matter(cmd):
    for name, ctx in _matrix().items():
        assert path_shell._check_bash(cmd, ctx).reason != _REFUSED, (name, cmd)


_PS_REFUSED = ("PowerShell denied: Deleting a whole drive, a system folder, a whole home folder or a star pattern "
               "right under one is blocked")


@pytest.mark.parametrize("cmd", [
    "Remove-Item -Recurse ~", "Remove-Item -Recurse $HOME", 'Remove-Item -Recurse "$HOME"',
    "Remove-Item -Recurse $env:USERPROFILE", "Remove-Item -Recurse C:\\", "Remove-Item -Recurse -Force ~",
    "Remove-Item -Recurse $HOME\\", "Remove-Item -Recurse -Force $HOME\\", "Remove-Item -Recurse ~\\*",
    "Remove-Item -Recurse $HOME\\*", "Remove-Item -Recurse -Force $HOME\\*", "Remove-Item -Recurse C:\\*",
    "rm -r ~", "rm -Recurse $HOME", "ri -r ~", "del -r $HOME", "rd -r ~", "erase -r ~", "rmdir -r $HOME",
    "Remove-Item ~ -Recurse", "Remove-Item -Path $HOME -Recurse", "Remove-Item -LiteralPath ~ -r",
    "Remove-Item -Rec ~", "Remove-Item -Recu $HOME", "Remove-Item -Recurse -Confirm:$false ~",
    "Remove-Item -r -ErrorAction SilentlyContinue $HOME",
])
def test_powershell_refuses_the_home_or_a_drive_with_the_recurse_switch_alone(cmd):
    for name, ctx in _matrix().items():
        d = _check_powershell(cmd, ctx)
        assert not d.allowed and d.reason == _PS_REFUSED, (name, cmd, d)


@pytest.mark.parametrize("cmd", [
    "Remove-Item -Recurse -Force ~\\build", "Remove-Item -Recurse $HOME\\build", "rm -r ~\\project\\node_modules",
    "Remove-Item -Recurse .\\build", "Remove-Item -Recurse $HOME\\Documents\\old", "Remove-Item ~\\notes.txt",
    "Get-ChildItem -Recurse ~", "Copy-Item -Recurse ~\\a ~\\b", "Remove-Item ~", "rm ~",
])
def test_powershell_answers_a_delete_inside_the_home_as_before(cmd):
    for name, ctx in _matrix().items():
        assert _check_powershell(cmd, ctx).reason != _PS_REFUSED, (name, cmd)


@pytest.mark.parametrize("cmd", [
    "docker run --rm alpine ls -R /", "docker run --rm alpine grep -r x /",
    "Remove-Item -Recurse .\\build; Set-Location ~", "rm -r dist; cd ~", "Remove-Item -Recurse .\\build; cd C:\\",
    "Remove-Item -Recurse .\\build; cd \\", "git rm -r --cached . ; cd ~", 'Write-Host "rm -r ~ is refused"',
    'git commit -m "no Remove-Item -Recurse ~ here"', "del -r .\\x; Get-ChildItem ~", "rd -r build; cd \\",
    "Remove-Item .\\a.txt; Get-ChildItem -Recurse ~", "Remove-Item -Recurse .\\build 2>$null; Get-ChildItem ~",
    "npm run del -- -r /",
])
def test_powershell_reads_the_recurse_switch_alone_in_its_own_statement(cmd):
    for name, ctx in _matrix().items():
        assert _check_powershell(cmd, ctx).reason != _PS_REFUSED, (name, cmd)


_LQ, _RQ, _LOWQ, _HIQ, _LDQ, _RDQ, _LOWDQ = "\u2018", "\u2019", "\u201a", "\u201b", "\u201c", "\u201d", "\u201e"
# Blanks PowerShell reads beside the space and the tab: a no-break space, a vertical tab, a form feed, an em space,
# an ideographic space, a next-line sign, a narrow no-break space, an ogham space and a thin space.
_PS_BLANKS = ["\u00a0", "\v", "\f", "\u2003", "\u3000", "\u0085", "\u202f", "\u1680", "\u2009"]
# Blanks to Python alone: a line that holds one is read both ways.
_PYTHONS_OWN_BLANKS = "\x1c\x1d\x1e\x1f\u2028\u2029"


@pytest.mark.parametrize("cmd", [
    "echo a # it's fine\nRemove-Item -Recurse ~\n# that's all", "Write-Host hi # don't\nRemove-Item -Recurse $HOME\n# won't",
    "# the user's cache\nRemove-Item -Recurse ~\n# don't stop", 'echo a # say "x\nRemove-Item -Recurse ~\n# say "y',
    "echo a # it's\r\nRemove-Item -Recurse ~\r\n# that's", "echo a # it's\rRemove-Item -Recurse ~\r# that's",
    "echo a #it's\nrm -r ~\n#that's", "echo a # it's\nRemove-Item -Recurse $HOME\\*\n# that's",
    "echo a # it's\nRemove-Item -Recurse C:\\\n# that's", "echo a; # it's\nRemove-Item -Recurse ~ ; # that's",
    "echo a | # it's\nRemove-Item -Recurse ~\n# that's", "{ echo a } # it's\nRemove-Item -Recurse ~\n# that's",
    "echo a # it's\nRemove-Item -Path ~ -Recurse\n# that's", 'echo a # it\'s # and "so" on\nRemove-Item -Recurse ~\n# that\'s "it"',
    "<# it's\n#>\nRemove-Item -Recurse ~\n<# that's #>", "echo a <# it's #>\nRemove-Item -Recurse ~\n<# that's #>",
    "echo a<# it's #>\nRemove-Item -Recurse ~\n# that's", "echo a <# it's\nstill #> ; Remove-Item -Recurse ~ # that's",
    f'echo {_LQ}it"s{_RQ}; Remove-Item -Recurse ~; echo {_LQ}that"s{_RQ}',
    f"echo {_LDQ}it's{_RDQ}; Remove-Item -Recurse $HOME; echo {_LDQ}that's{_RDQ}",
    f'echo {_LOWQ}it"s{_HIQ}; Remove-Item -Recurse ~; echo {_LQ}that"s{_RQ}',
    f"echo {_LOWDQ}it's{_RDQ}; Remove-Item -Recurse ~; echo {_LDQ}that's{_LOWDQ}",
    f'echo {_LQ}it"s{_RQ}\nRemove-Item -Recurse ~\necho {_LQ}that"s{_RQ}',
    f'echo {_LQ}it"s{_LQ}; Remove-Item -Recurse ~; echo {_LQ}that"s{_LQ}',
    f"echo {_LOWDQ}it's{_LOWDQ}; Remove-Item -Recurse $HOME; echo {_LOWDQ}that's{_LOWDQ}",
    "Get-Date\n# it's\nRemove-Item -Recurse ~\n# that's", "echo a;# it's\nRemove-Item -Recurse ~\n# that's",
    "echo a|# it's\nRemove-Item -Recurse ~\n# that's", "echo a&&# it's\nRemove-Item -Recurse ~\n# that's",
    "echo a ` # it's\nRemove-Item -Recurse ~\n# that's",
    *(f"echo a{blank}# it's fine\nRemove-Item -Recurse ~\n# that's all" for blank in _PS_BLANKS),
    *(f'echo a{sign}# "\nx"\necho z # it\'s\nRemove-Item -Recurse ~\n# that\'s' for sign in _PYTHONS_OWN_BLANKS),
    *(f"echo a{sign}# it's fine\nRemove-Item -Recurse ~\n# that's all" for sign in _PYTHONS_OWN_BLANKS),
    'echo a\u00a0# say "x\nRemove-Item -Recurse ~\n# say "y', "Get-Date\u00a0# it's\nrm -r $HOME\n# that's",
])
def test_powershell_refuses_the_whole_home_after_a_comment_or_typographic_quotes(cmd):
    for name, ctx in _matrix().items():
        d = _check_powershell(cmd, ctx)
        assert not d.allowed and d.reason == _PS_REFUSED, (name, cmd, d)


@pytest.mark.parametrize("row, plain", [
    ("<# note #> Remove-Item -Recurse ~", "Remove-Item -Recurse ~"), ("Remove-Item<# x #>-Recurse ~", "Remove-Item -Recurse ~"),
    ("Remove-Item <#\n#> -Recurse ~", "Remove-Item -Recurse ~"), ("<#a#><#b#>Remove-Item -Recurse $HOME", "Remove-Item -Recurse $HOME"),
    ("echo a<# x #># it's\nRemove-Item -Recurse ~\n# that's", "Remove-Item -Recurse ~"),
    ("echo a # it's\nRemove-Item C:\\Users\\frank\\notes.txt\n# that's", "Remove-Item C:\\Users\\frank\\notes.txt"),
    ("echo a # it's\nRemove-Item -Recurse -Force C:\\Users\\frank\\Documents\n# that's", "Remove-Item -Recurse -Force C:\\Users\\frank\\Documents"),
    ("echo a # it's fine\nRemove-Item -Recurse .\\build\n# that's all", "Remove-Item -Recurse .\\build"),
    ("Write-Host hi # don't\nGet-Content C:\\Users\\bob\\secret.txt\n# won't", "Get-Content C:\\Users\\bob\\secret.txt"),
    (f"echo {_LQ}it\"s{_RQ}; Remove-Item C:\\Users\\frank\\notes.txt; echo {_LQ}that\"s{_RQ}", "Remove-Item C:\\Users\\frank\\notes.txt"),
    ("echo a\u00a0# it's\nRemove-Item C:\\Users\\frank\\notes.txt\n# that's", "Remove-Item C:\\Users\\frank\\notes.txt"),
    ("echo a\u00a0# it's\nGet-Content C:\\Users\\bob\\secret.txt\n# that's", "Get-Content C:\\Users\\bob\\secret.txt"),
    # A statement whose quote signs are typographic answers as the same with plain quotes.
    (f'echo {_LQ}a"{_RQ}; Remove-Item C:\\Users\\frank\\notes.txt -Exclude {_LQ}b"{_RQ}',
     "Remove-Item C:\\Users\\frank\\notes.txt -Exclude x"),
    (f'echo {_LQ}a"{_RQ}; Select-String {_LQ}b"{_RQ} C:\\Users\\bob\\secret.txt', "Select-String x C:\\Users\\bob\\secret.txt"),
    (f"echo {_LDQ}a'{_RDQ}; Set-Content C:\\Users\\bob\\secret.txt {_LDQ}b'{_RDQ}", "Set-Content C:\\Users\\bob\\secret.txt x"),
    (f'echo {_LQ}a"{_RQ}; Frobnicate-Thing {_LQ}b"{_RQ}', "Frobnicate-Thing x"),
    (f"Remove-Item {_LQ}C:\\Users\\frank\\notes.txt{_RQ}", "Remove-Item 'C:\\Users\\frank\\notes.txt'"),
    (f"echo hi > {_LQ}C:\\Users\\bob\\secret.txt{_RQ}", "echo hi > 'C:\\Users\\bob\\secret.txt'"),
    (f"Remove-Item -Recurse {_LQ}~{_RQ}", "Remove-Item -Recurse '~'"), (f"Remove-Item -Recurse {_LQ}~{_RQ} -Force", "Remove-Item -Recurse '~'"),
    # A here-string is its value, and a braced variable one word.
    ("Remove-Item @'\nC:\\Users\\frank\\notes.txt\n'@", "Remove-Item 'C:\\Users\\frank\\notes.txt'"),
    ("Get-Content @'\r\nC:\\Users\\bob\\secret.txt\r\n'@", "Get-Content 'C:\\Users\\bob\\secret.txt'"),
    ("Get-Content -Path @'\nnotes x\n'@ C:\\Users\\bob\\secret.txt", "Get-Content -Path 'notes x' C:\\Users\\bob\\secret.txt"),
    ("Write-Host @'\nit's\n'@; Get-Content C:\\Users\\bob\\secret.txt -Delimiter @'\nthat's\n'@",
     "Get-Content C:\\Users\\bob\\secret.txt"),
    ("Write-Host ${a'b}; Get-Content C:\\Users\\bob\\secret.txt -Delimiter ${c'd}", "Get-Content C:\\Users\\bob\\secret.txt"),
    ("Write-Host @'\nit's\n'@; Get-Content -Path @'\nnotes x\n'@ C:\\Users\\bob\\secret.txt # '",
     "Get-Content -Path 'notes x' C:\\Users\\bob\\secret.txt"),
    ('Get-Content @"\nC:\\Users\\b`ob\\secret.txt\n"@', "Get-Content C:\\Users\\bob\\secret.txt"),
])
def test_powershell_reads_a_line_after_a_comment_as_its_plain_form(row, plain):
    _at_least(_check_powershell, row, plain)


@pytest.mark.parametrize("row, plain", [
    ("Write-Host hi # don't\nGet-ChildItem ~\n# won't", "Write-Host hi\nGet-ChildItem ~"),
    ("Remove-Item -Recurse .\\build # clean up", "Remove-Item -Recurse .\\build"),
    ("Remove-Item -Recurse .\\build <# clean #>", "Remove-Item -Recurse .\\build"),
    ('echo "a # b"; Get-Date', 'echo "a"; Get-Date'), ("echo 'a # b'; Get-Date", "echo 'a'; Get-Date"),
    ("echo a#b; Get-Date", "echo ab; Get-Date"), ('Write-Host "#not a comment" # a comment', 'Write-Host "x"'),
    ("$a = 1 # one\n$b = 2 # two", "$a = 1\n$b = 2"), ('git commit -m "fix #12"; git push', 'git commit -m "x"; git push'),
    ("Write-Host ${a #b}; Get-Date", "Write-Host x; Get-Date"), ("echo a `# not a comment; Get-Date", "echo a; Get-Date"),
    ("echo a # x\nGet-ChildItem -Recurse ~", "echo a\nGet-ChildItem -Recurse ~"),
    (f"Write-Host {_LQ}done{_RQ}", "Write-Host 'done'"), (f"Write-Host {_LDQ}done{_RDQ}; Get-Date", 'Write-Host "done"; Get-Date'),
    (f"Write-Host Don{_RQ}t; Get-Date", "Write-Host Dont; Get-Date"),
    # A sign inside a word is no comment, and a block comment that nothing ends runs to the end.
    ("echo a#it's\nRemove-Item .\\x\necho b's", "echo a"), ("echo `a#it's\nRemove-Item .\\x\necho b's", "echo a"),
    (f'Write-Host a <# {_LQ}it"s{_RQ}; Remove-Item .\\x; {_LQ}that"s{_RQ}', "Write-Host a"),
    # A here-string is one word, whatever its lines hold.
    (f"Set-Content notes.md @'\nDon{_RQ}t stop\nKeep the cache for later\n'@",
     "Set-Content notes.md @'\nDont stop\nKeep the cache for later\n'@"),
    (f"Set-Content notes.md @'\n\u0391\u03c0{_RQ} \u03cc\u03bb\u03b1\n\u0394\u03b9\u03b1\u03b3\u03c1\u03b1\u03c6\u03ae\n'@",
     "Set-Content notes.md @'\n\u0391\u03c0 \u03cc\u03bb\u03b1\n\u0394\u03b9\u03b1\u03b3\u03c1\u03b1\u03c6\u03ae\n'@"),
    (f'Add-Content log.txt @"\n3{_RDQ} pipe; cut here\n"@', 'Add-Content log.txt @"\n3 pipe; cut here\n"@'),
    (f"Set-Content notes.md @'\nDon{_RQ}t run this:\nRemove-Item -Recurse ~\n'@",
     "Set-Content notes.md @'\nDont run this:\nRemove-Item -Recurse ~\n'@"),
    (f"git commit -m @'\nFix the user{_RQ}s cache\n\nDrop stale entries; keep the rest\n'@",
     "git commit -m @'\nFix the users cache\n\nDrop stale entries; keep the rest\n'@"),
    ('echo @"\n\'@\nRemove-Item -Recurse ~\n"@', "echo x"),
    ('Remove-Item @"\nC:\\Users\\fr`ank\\notes.txt\n"@', "Remove-Item C:\\Users\\frank\\notes.txt"),
    ("Set-Content n.md @'\nsee 'a'@b here\nRemove-Item -Recurse ~\n'@", "Set-Content n.md x"),
    (f"Set-Content notes.md @'\u00a0\nDon{_RQ}t stop\nKeep the cache\n'@", "Set-Content notes.md @'\nDont stop\nKeep the cache\n'@"),
    # A path between typographic quotes is the same path.
    (f"Get-Content {_LQ}C:\\Users\\bob\\secret.txt{_RQ}", "Get-Content 'C:\\Users\\bob\\secret.txt'"),
    (f"Get-Content -Path {_LDQ}C:\\Users\\bob\\secret.txt{_RDQ}", 'Get-Content -Path "C:\\Users\\bob\\secret.txt"'),
])
def test_powershell_answers_a_line_with_a_comment_as_it_does_without_it(row, plain):
    for name, ctx in _matrix().items():
        d = _check_powershell(row, ctx)
        assert _rank(d) == _rank(_check_powershell(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("cmd", [
    "echo ${a'b}\nRemove-Item -Recurse ~\necho ${c'd}", 'echo ${a"b}; Remove-Item -Recurse ~; echo ${c"d}',
    "echo ${a'b}\nRemove-Item -Recurse ~\n# x'", f"echo ${{a{_RQ}b}}\nRemove-Item -Recurse ~\necho ${{c{_RQ}d}}",
    "Get-Date ${'}\nrm -r $HOME\nGet-Date ${'}", "echo ${a`}'b}\nRemove-Item -Recurse ~\necho ${c'd}",
    "echo @'\nit's\n'@\nRemove-Item -Recurse ~\n# x'", 'echo @"\nsay "hi\n"@\nRemove-Item -Recurse ~\n# x"',
    "$s = @'\nit's\n'@\nRemove-Item -Recurse ~\n# x'", "Write-Host @'\nit's\n'@; Remove-Item -Recurse ~ # x'",
    "echo @'\nit's\n'@\nRemove-Item -Recurse ~\necho @'\nthat's\n'@", "Get-Date @'\n'\n'@\nRemove-Item -Recurse ~\n#'",
    "echo @'  \r\nit's\r\n'@\r\nRemove-Item -Recurse ~\r\n# x'", f"echo a@'\nx{_RQ}\nRemove-Item -Recurse ~\n'@ {_RQ}",
    f"echo ${{a #}} 'x\necho y' # it's {_RQ}\nRemove-Item -Recurse ~\n# that's",
    f'echo ${{a #}} "x\necho y" # say "hi {_RDQ}\nRemove-Item -Recurse ~\n# say "so',
    f"echo ${{a #}} 'x\necho y' # it's {_RQ}\nrm -r $HOME\\*\n# that's",
    f"Remove-Item -Recurse {_LDQ}$HOME{_RDQ}",
    "echo (Remove-Item -Recurse -Force ~)", "echo $(Remove-Item -Recurse -Force ~)", 'echo "$(Remove-Item -Recurse -Force ~)"',
    "Write-Host (Remove-Item -Recurse -Force C:\\)", "(Remove-Item -Recurse -Force ~)", "if ($true) {Remove-Item -Recurse -Force ~}",
    "& {Remove-Item -Recurse -Force $HOME}", "Get-Date; (rm -r -fo ~)", "[void](Remove-Item -Recurse -Force ~)",
    "Write-Output @(Remove-Item -Recurse -Force $env:USERPROFILE)", "Remove-Item -Recurse (Resolve-Path ~)",
    "echo @'\u00a0\nit's\n'@\nRemove-Item -Recurse ~\n# x'",
])
def test_powershell_refuses_the_whole_home_beside_a_here_string_or_a_braced_variable(cmd):
    for name, ctx in _matrix().items():
        d = _check_powershell(cmd, ctx)
        assert not d.allowed and d.reason == _PS_REFUSED, (name, cmd, d)


@pytest.mark.parametrize("cmd", [
    "Remove-Item .\\a.txt; Get-ChildItem -Recurse -Force ~", "Remove-Item -Recurse -Force .\\build; if ($x) {cd ~}",
])
def test_powershell_holds_the_known_false_refusals_the_page_names(cmd):
    # Each is no whole delete: both are known false refusals, and a change to either is a ruling.
    for name, ctx in _matrix().items():
        assert _check_powershell(cmd, ctx).reason == _PS_REFUSED, (name, cmd)


@pytest.mark.parametrize("cmd", [
    "Write-Host ${a #}; Remove-Item -Recurse ~", "Write-Host ${a #'}; Remove-Item -Recurse ~", "echo a#b; Remove-Item -Recurse ~",
    "echo a `# b; Remove-Item -Recurse ~", "echo 'a # b'; Remove-Item -Recurse ~", 'echo "a <# b"; Remove-Item -Recurse ~; echo "#> c"',
    "Write-Host ${x #}\nRemove-Item -Recurse $HOME", f"echo {_LQ}a # b{_RQ}; Remove-Item -Recurse ~",
])
def test_powershell_judges_a_line_after_a_sign_it_reads_as_written(cmd):
    for name, ctx in _matrix().items():
        assert not _check_powershell(cmd, ctx).allowed, (name, cmd)


@pytest.mark.parametrize("cmd", [
    "if (Test-Path ~) { Remove-Item -Recurse ~ }", "& { Remove-Item -Recurse ~ }",
    "1..1 | ForEach-Object { Remove-Item -Recurse ~ }", "try { Remove-Item -Recurse ~ } catch { }",
])
def test_powershell_refuses_a_delete_inside_a_script_block(cmd):
    for name, ctx in _matrix().items():
        d = _check_powershell(cmd, ctx)
        assert not d.allowed and d.reason == _PS_REFUSED, (name, cmd, d)


@pytest.mark.parametrize("size", [64 * 1024, 120 * 1024])
@pytest.mark.parametrize("make", [
    lambda n: "Remove-Item -Recurse " + "/" * n + "x", lambda n: "Remove-Item -Recurse " + "\\" * n + "x",
    lambda n: "Remove-Item -Recurse C:" + "\\" * n + "x", lambda n: "Remove-Item -Recurse $HOME" + "\\" * n + "x",
    lambda n: "Remove-Item -Recurse " + " ".join(["/" * 1000 + "x"] * (n // 1002)),
], ids=["slashes", "backslashes", "after-a-drive", "after-the-home", "runs-of-a-thousand"])
def test_powershell_floor_reads_a_long_run_of_separators_in_one_pass(make, size):
    # Each row costs about 0.1 seconds on the reference machine: the bound keeps a loaded
    # box green.
    started = thread_cpu()
    _check_powershell(make(size), _matrix()["remote-windows-editor"])
    assert thread_cpu() - started < cpu_bound(1), size


@pytest.mark.parametrize("size", [64 * 1024, 120 * 1024])
@pytest.mark.parametrize("unit, head, tail", [
    ("<# x #> ", "Remove-Item ", " -Recurse ~"), ("x", "<# ", ""),
    ("#>", "<#", ""), ("a#", "", ""), ("#\n", "", ""), ("a `# b # c`\n", "", ""),
    ("@'\nit's\n'@\n", "", ""), ("${a'b} ", "", ""), ("x", "echo ${", ""), ("x\n", "echo @'\n", ""), ("@' ", "", ""),
    ("a\u00a0# it's\n", "", ""),
], ids=["between-a-delete-and-its-switch", "an-open-block-comment", "block-comment-ends",
        "signs-inside-words", "signs-on-their-own-lines", "comments-and-backticks",
        "here-strings", "braced-variables", "an-open-braced-variable", "an-open-here-string", "here-string-openings",
        "blanks-before-signs"])
def test_powershell_reads_a_long_line_of_comments_in_one_pass(unit, head, tail, size):
    # Each row costs at most about 0.2 seconds on the reference machine: the bound keeps a loaded
    # box green.
    line = head + unit * ((size - len(head) - len(tail)) // len(unit)) + tail
    started = thread_cpu()
    _check_powershell(line, _matrix()["remote-windows-editor"])
    assert thread_cpu() - started < cpu_bound(1), size


def test_powershell_reads_twice_the_line_in_twice_the_time():
    # The units are the command check's private kit (tests/auth/test_check_time.py), and the row skips without
    # it. The best of three at 256 KB and at 512 KB, about 0.1 and 0.2 seconds on the reference machine: a
    # reading that grows with the square of the line takes four times as long at twice the length.
    from tests.auth.test_check_time import private

    def best(unit, size):
        line = unit * (size // len(unit))
        times = []
        for _ in range(3):
            started = thread_cpu()
            _split_powershell_segments(line, own_reading=True)
            times.append(thread_cpu() - started)
        return min(times)

    for index, unit in enumerate(private()["growth"]["floor_units"]):
        once, twice = best(unit, 256 * 1024), best(unit, 512 * 1024)
        assert twice < 2.6 * once + 0.01, (index, once, twice)


@pytest.mark.parametrize("text", [
    "(r''m -rf ~) 2>&1", "({r,}m -rf /) >/dev/null", "r''m -rf />f", "(r\\m -rf ~/)>>log",
])
def test_the_floor_reads_each_command_as_the_shell_runs_it(text):
    assert _catastrophe_seen(text, words=True) == _REFUSED.removeprefix("Bash denied: ")


@pytest.mark.parametrize("text", [
    "echo \"(r''m -rf ~) 2>&1\"", 'rm -rf "~)" 2>&1', "git commit -m '(rm -rf /) >x'",
    "printf '%s\\n' '(r''m -rf ~)' >f",
    "'r$()m' -rf ~", 'echo "r$()m -rf ~"', "printf '%s' 'r${x}m -rf ~'", "r$xm -rf ~",
    'rm -rf "$TMPDIR/build$(date +%s)"', "r${x}m -rf ./build", "r$10m -rf ~", "'r$1m' -rf ~",
])
def test_a_delete_held_in_quotes_stays_a_word_in_the_view(text):
    assert _catastrophe_seen(text, words=True) is None


@pytest.mark.parametrize("text", ["echo rm -r ~", "echo r$()m -r ~", "printf '%s\\n' \"r$(date)m\" -r ~"])
def test_a_delete_named_by_another_commands_words_is_a_known_false_refusal(text):
    # No delete runs: the name, an expansion between its letters too, the recursive flag and the bare home are
    # words of another command. The page names the class, and a change to it is a ruling.
    assert _catastrophe_seen(text, words=True) is not None


def test_an_undeclared_tool_argument_is_read_as_words_too():
    d = path_policy._unknown_tool_dangerous_scan({"note": "rm -rf $'/'"})
    assert not d.allowed and "Deleting the root" in d.reason
    assert path_policy._unknown_tool_dangerous_scan({"note": "it's fine"}).allowed


# --- awk ---------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "awk 'BEGIN{system(\"date\")}'",
    "awk '{print | \"sort\"}' f.txt",
    "awk '{print |& \"cat\"}' f.txt",
    "awk 'BEGIN{\"date\" | getline d; print d}'",
    "awk 'BEGIN { while ((getline line < \"x.md\") > 0) print line }'",
    "awk '{i++ / 2; print | \"cat\"}' f.txt",
    "awk '@load \"filefuncs\"; BEGIN{print 1}'",
    "awk -f prog.awk f.txt", "awk -fprog.awk f.txt", "awk --fil=prog.awk f.txt",
    "awk --file prog.awk f.txt", "awk -E prog.awk", "awk --exe prog.awk",
    "awk -i lib.awk '{print}' f.txt", "awk -l filefuncs 'BEGIN{}'", "awk --load=x 'BEGIN{}'",
    "awk -W exec prog.awk", "awk --dump-variables=v.txt 'BEGIN{}'", "awk -ov.txt '{print}'",
    "awk -e 'BEGIN{system(\"date\")}'", "awk --source='{print | \"sh\"}'",
    "LC_ALL=C awk '{print | \"sort\"}' f.txt",
    # a getopt cluster: the letters before the value-taking one are switches
    "awk -bf p.awk data.txt", "awk -bl ordchr 'BEGIN{}'", "awk -bi lib.awk '{print}' f.txt",
    "awk -cbE p.awk", "awk -bo '{print}'", "awk -be 'BEGIN{system(\"date\")}'",
    # gawk's -W name=value is the long option
    "awk -W file=p.awk f.txt", "awk -Wsource='{print | \"sh\"}'", "awk -W load=ordchr 'BEGIN{}'",
    # gawk's indirect call
    "awk 'BEGIN{f=\"sys\" \"tem\"; @f(\"id\")}'", "awk '{ @handler ($0) }' f.txt",
])
def test_an_awk_program_that_can_start_a_command_reads_as_extended(cmd):
    assert program_effects("awk", cmd).runs
    ctx = _matrix()["editor"]
    assert path_shell._check_bash(cmd, ctx).permission_tier == "extended"


@pytest.mark.parametrize("cmd", [
    "awk '{print $1}' f.txt",
    "awk -F, -v OFS=';' '{print $1, $2}' f.txt",
    "awk '/a|b/ {print $1}' f.txt",
    "awk '{ if ($1 > 3 || $2 < 1) print }' f.txt",
    "awk '$3 > 100' f.txt",
    "awk 'BEGIN { x = 10 / 2; print x }'",
    "awk '/x/{n++} /y|z/{m++} END{print n, m}' f.txt",
    "awk -F'|' '{print $2}' f.txt",
    "awk '{print \"a|b\"}' f.txt",
    "awk 'NR > 1 { print $0 } # a | in a comment' f.txt",
    "awk -bv x=1 '{print x}' f.txt", "awk -bF, '{print $2}' f.txt", "awk -W posix '{print}' f.txt",
    "awk 'BEGIN{print \"me@example.com\"}'", "awk -b '{print}' f.txt",
])
def test_a_plain_awk_program_stays_read_tier(cmd):
    assert not program_effects("awk", cmd).runs
    ctx = _matrix()["editor"]
    assert path_shell._check_bash(cmd, ctx).permission_tier == "read"


@pytest.mark.parametrize("cmd", [
    "awk --source='{print}' /users/bob/workspace/notes.txt",
    "awk -e '{print}' /users/bob/workspace/notes.txt",
    "awk --sourc '{print}' /users/bob/workspace/notes.txt",
])
def test_a_program_given_by_an_option_leaves_every_operand_a_checked_file(cmd):
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert not d.allowed and "cannot read other users' files" in d.reason


# --- what an awk or sed program writes, runs and reads ------------------------

_OTHER = "/users/bob/workspace/x"
_OWN = "/users/alice/workspace/out.txt"
# Each writes the file it names; the in-place spellings write their operand.
_WRITES = [
    "awk '{print > \"{f}\"}' f.txt",
    "awk '{printf \"%s\\n\", $1 >> \"{f}\"}' f.txt",
    "awk 'NR > 1 {print $0 > \"{f}\"; close(\"{f}\")}' f.txt",
    "sed -n 'w {f}' f.txt",
    "sed -n '/x/W {f}' f.txt",
    "sed 's/a/b/w {f}' f.txt",
    "sed -e 's/a/b/' -e 'w {f}' f.txt",
    "sed '/x/{{w {f}\n}}' f.txt",
    "sed --in-place 's/a/b/' {f}",
    "sed --in-place=.bak 's/a/b/' {f}",
    "sed --in 's/a/b/' {f}",
    "sed -ni 's/a/b/p' {f}",
    "sed -Ei 's/a/b/' {f}",
    "sed -e 's/a/b/' -i {f}",
]


@pytest.mark.parametrize("form", _WRITES)
def test_a_program_that_writes_another_persons_file_is_refused_as_an_in_place_edit_is(form):
    cmd = form.replace("{f}", _OTHER).replace("{{", "{").replace("}}", "}")
    for name in ("viewer", "editor", "manager", "service", "remote-user-editor", "remote-mac-editor"):
        ctx = _matrix()[name]
        d = path_shell._check_bash(cmd, ctx)
        edit = path_shell._check_bash(f"sed -i s/a/b/ {_OTHER}", ctx)
        assert not d.allowed and f"write path '{_OTHER}'" in d.reason, (cmd, name, d)
        assert d.reason == edit.reason, (cmd, name)


@pytest.mark.parametrize("form", _WRITES)
def test_a_program_that_writes_the_persons_own_file_takes_the_edit_tier(form):
    cmd = form.replace("{f}", _OWN).replace("{{", "{").replace("}}", "}")
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert d.allowed and d.permission_tier == "edit", (cmd, d)


@pytest.mark.parametrize("cmd", [
    "awk 'BEGIN{print 1 > \"/sys/x\"}'", "awk '{print >> \"/proc/x\"}' f.txt",
    "sed -n 'w /sys/x' f.txt", "sed 's/a/b/w /proc/x' f.txt",
])
def test_a_program_that_writes_host_state_meets_the_floor(cmd):
    m = _matrix()
    for name in ("editor", "admin-agent", "remote-user-editor", "remote-full-viewer"):
        d = path_shell._check_bash(cmd, m[name])
        assert not d.allowed and "blocked" in d.reason, (name, d)
    d = path_shell._check_bash(cmd, m["remote-full-editor"])
    assert d.allowed and d.destructive, d


@pytest.mark.parametrize("cmd", [
    "sed 'e date' f.txt", "sed -n '1e date' f.txt", "sed 's/.*/date/e' f.txt",
    "sed -e 's/a/b/' -e 'e date' f.txt", "sed 's/x/y/ge' f.txt",
])
def test_a_sed_script_that_runs_a_command_reads_as_extended(cmd):
    assert program_effects("sed", cmd).runs
    assert path_shell._check_bash(cmd, _matrix()["editor"]).permission_tier == "extended"


@pytest.mark.parametrize("cmd", [
    f"sed '1r {_OTHER}' f.txt", f"sed 'R {_OTHER}' f.txt", f"sed -n '$r {_OTHER}' f.txt",
])
def test_a_file_a_sed_script_reads_is_a_checked_read(cmd):
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert not d.allowed and f"read path '{_OTHER}'" in d.reason, d


@pytest.mark.parametrize("cmd", [
    'awk "$prog" f.txt', "awk $prog f.txt", 'sed "$script" f.txt', 'sed -e "${s}" f.txt',
    "sed -f script.sed f.txt", "sed --file=script.sed f.txt",
    "awk '{print $1 > $2}' f.txt", "awk '{print > ($1 \".txt\")}' f.txt",
    "awk '{print > \"out\" n}' f.txt",
])
def test_a_program_or_a_file_name_that_is_not_in_the_text_asks(cmd):
    name = cmd.split()[0]
    assert program_effects(name, cmd).unread, cmd
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert d.allowed and d.permission_tier == "ask", (cmd, d)


@pytest.mark.parametrize("cmd, tier", [
    # a variable inside a script is no program given by a variable
    ('sed -n "${a},${b}p" f.txt', "read"), (f'sed -i "s/$old/$new/g" {_OWN}', "edit"),
    ("sed '$d' f.txt", "read"), ("sed -n '$p' f.txt", "read"),
    ("awk '$x' f.txt", "read"),
    # a comparison, with a string too, and a > inside a regular expression are no writes
    ("awk '$1 > \"m\"' f.txt", "read"), ("awk '$2 >= \"2024-01-01\" {print}' f.txt", "read"),
    ("awk '/a>b/' f.txt", "read"), ("awk '{ print ($1 > 2) }' f.txt", "read"),
    ("awk '/<div>/ {n++} END {print n}' page.html", "read"),
    # a stream is no file
    ("awk '{print > \"/dev/stderr\"}' f.txt", "read"), ("sed -n 'w /dev/stdout' f.txt", "read"),
    # sed's text, blocks, labels and the usual scripts
    ("sed '/x/a write this' f.txt", "read"), ("sed '1i\\\nw header' f.txt", "read"),
    ("sed '2c e replaced' f.txt", "read"), ("sed -n '/start/,/end/{p}' f.txt", "read"),
    ("sed ':a;N;$!ba;s/\\n/ /g' f.txt", "read"), ("sed -e :a -e '$!N;s/\\n//;ta' f.txt", "read"),
    ("sed -n '1,20p' f.txt", "read"), ("sed -E 's/(a)/\\1/g' f.txt", "read"),
    ("sed 's|/a|/b|g' f.txt", "read"), ("sed 's#x#y#' f.txt", "read"), ("sed 'y/abc/xyz/' f.txt", "read"),
    ("sed -n '1!G;h;$p' f.txt", "read"), ("sed '/start/,/end/d' f.txt", "read"),
    ("sed -e 's/a/b/' -e 's/c/d/' f.txt", "read"), ("sed 's/w/x/' f.txt", "read"),
    ("sed -n '/^w/p' f.txt", "read"), ("sed -n 's/^r //p' f.txt", "read"),
    (f"sed -i 's/a/b/' {_OWN}", "edit"), (f"sed -i.bak 's/a/b/' {_OWN}", "edit"),
])
def test_the_daily_forms_keep_their_tier(cmd, tier):
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert d.allowed and d.permission_tier == tier, (cmd, d)


_VARIABLE_FORMS = [
    'sed -n "${V}p" f.txt', 'sed "${V}d" f.txt', 'sed "1,${V}d" f.txt',
    'sed -i "${V}s/a/b/" f.txt', 'sed -n "1,${V}p" f.txt', 'sed "${V}q" f.txt',
]
_VARIABLE_NAMES = ["line", "n", "start", "end", "w", "width", "row", "e", "LINE", "num"]


@pytest.mark.parametrize("form", _VARIABLE_FORMS)
def test_a_variable_inside_a_double_quoted_script_is_a_value(form):
    """Each answers as its form with a number in the variable's place, in
    every place of the matrix."""
    pairs = [(form.replace("V", name), form.replace("${V}", "5")) for name in _VARIABLE_NAMES]
    pairs += [('sed -n "${start},${end}p" f.txt', 'sed -n "5,5p" f.txt'),
              ('sed -n "\\$p" f.txt', "sed -n '$p' f.txt")]
    for name, ctx in _matrix().items():
        for cmd, literal in pairs:
            assert path_shell._check_bash(cmd, ctx) == path_shell._check_bash(literal, ctx), (name, cmd)


@pytest.mark.parametrize("cmd", [
    'sed "p;$x" f.txt', 'sed "1$c" f.txt', 'sed "s/a/b/$flags" f.txt', 'sed "w $out" f.txt',
    'sed -n "/x/b$label" f.txt', 'awk "{print > \\"$out\\"}" f.txt',
])
def test_a_command_letter_a_flag_or_a_file_name_a_variable_gives_asks(cmd):
    assert program_effects(cmd.split()[0], cmd).unread, cmd
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert d.allowed and d.permission_tier == "ask", (cmd, d)


@pytest.mark.parametrize("cmd", [
    "awk '{print > \"/dev/null\"}' f.txt", "awk '{print > \"/dev/stdout\"}' f.txt",
    "awk '{print > \"/dev/fd/2\"}' f.txt", "sed -n 'w /dev/null' f.txt",
])
def test_a_print_to_a_stream_s_own_name_is_no_write_of_a_file(cmd):
    assert program_effects(cmd.split()[0], cmd).writes == ()
    for name in ("viewer", "manager", "service", "remote-user-editor", "remote-mac-editor"):
        d = path_shell._check_bash(cmd, _matrix()[name])
        assert d.allowed and d.permission_tier == "read", (name, d)


# --- where a sed ends a part of its script -------------------------------------

@pytest.mark.parametrize("cmd", [
    "sed 's/[^/]*$//' f.txt", "sed 's/[/]$//' f.txt", "sed -E 's/[a-z/]+/x/' f.txt",
    "sed -n '/[/]/p' f.txt", "sed 's/[[:alpha:]/]/X/' f.txt", "sed 's/[]a/]/X/g' f.txt",
    "sed -n '\\,[,],p' f.txt",
])
def test_a_bracket_expression_that_holds_the_delimiter_is_read_whole(cmd):
    effects = program_effects("sed", cmd)
    assert not effects.unread and not effects.runs and effects.writes == (), cmd
    for name in ("editor", "remote-user-editor", "remote-mac-editor"):
        d = path_shell._check_bash(cmd, _matrix()[name])
        assert d.allowed and d.permission_tier == "read", (cmd, name, d)


@pytest.mark.parametrize("form", [
    "sed 's/[/]/x/w {f}' f.txt", "sed '/[/]/w {f}' f.txt", "sed 's/[/]/x/;w {f}' f.txt",
    "sed -n '\\,[,],w {f}' f.txt", "sed 's/[[:alpha:]/]/x/w {f}' f.txt",
])
def test_a_write_after_a_bracketed_delimiter_is_seen(form):
    cmd = form.replace("{f}", _OTHER)
    for name in ("editor", "remote-user-editor", "remote-mac-editor"):
        d = path_shell._check_bash(cmd, _matrix()[name])
        assert not d.allowed and f"write path '{_OTHER}'" in d.reason, (cmd, name, d)


@pytest.mark.parametrize("cmd", ["sed 's/[/]/x/e' f.txt", "sed 's/[/]/x/;e date' f.txt"])
def test_a_run_after_a_bracketed_delimiter_is_seen(cmd):
    assert program_effects("sed", cmd).runs
    assert path_shell._check_bash(cmd, _matrix()["remote-mac-editor"]).permission_tier == "extended"


def test_where_the_seds_part_ways_the_script_is_unread_with_each_reading_s_effects():
    # GNU's and BSD's sed read the bracket whole, an older sed does not: the
    # two readings write different files.
    effects = program_effects("sed", "sed 's/[/]/w/w out.txt' f.txt")
    assert effects.unread and set(effects.writes) == {"out.txt", "/w out.txt"}
    # A script no sed parses runs nothing, and asks.
    effects = program_effects("sed", "sed 's/a/[/]/' f.txt")
    assert effects.unread and effects.writes == ()


# --- a regular expression after awk's words -------------------------------------

@pytest.mark.parametrize("form", [
    "awk '{print /\"/; print > \"{f}\"}' f.txt",
    "awk '{print /\\\"/; print > \"{f}\"}' f.txt",
    "awk '{print /#/; print > \"{f}\"}' f.txt",
    "awk '{printf /\"/; print > \"{f}\"}' f.txt",
    "awk 'function g() {{ return /\"/ }} {{print > \"{f}\"}}' f.txt",
])
def test_a_write_after_a_regular_expression_that_follows_print_is_seen(form):
    cmd = form.replace("{f}", _OTHER).replace("{{", "{").replace("}}", "}")
    plain = path_shell._check_bash(f"awk '{{print > \"{_OTHER}\"}}' f.txt", _matrix()["editor"])
    for name in ("editor", "manager", "remote-user-editor"):
        d = path_shell._check_bash(cmd, _matrix()[name])
        assert not d.allowed and f"write path '{_OTHER}'" in d.reason, (cmd, name, d)
    assert path_shell._check_bash(cmd, _matrix()["editor"]).reason == plain.reason


@pytest.mark.parametrize("cmd", [
    "awk '{print /\"/; print | \"sort\"}' f.txt", "awk '{print /#/; print | \"sort\"}' f.txt",
    "awk '{printf /\"/; print |& \"cat\"}' f.txt",
])
def test_a_pipe_after_a_regular_expression_that_follows_print_runs(cmd):
    assert program_effects("awk", cmd).runs
    assert path_shell._check_bash(cmd, _matrix()["editor"]).permission_tier == "extended"


@pytest.mark.parametrize("cmd, tier", [
    ("awk '{print $NF / 2}' f.txt", "read"), ("awk '$1 ~ /x/ {print}' f.txt", "read"),
    ("awk '{n = NR / 2; print n}' f.txt", "read"), ("awk '{print (a) / 2}' f.txt", "read"),
    ("awk '{print /x}' f.txt", "ask"),
])
def test_a_division_stays_a_division_and_an_open_expression_asks(cmd, tier):
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert d.allowed and d.permission_tier == tier, (cmd, d)


# --- a program's file -----------------------------------------------------------

@pytest.mark.parametrize("form", [
    "awk -f {f} f.txt", "awk -bf {f} f.txt", "awk -E {f}", "awk --exec={f}", "awk --fil {f} f.txt",
    "awk -W exec {f}", "awk -W file={f} f.txt", "sed -f {f} f.txt", "sed --file={f} f.txt",
    "sed -nf {f} f.txt",
])
def test_a_program_s_file_is_a_read_path(form):
    cmd = form.replace("{f}", _OTHER)
    assert _OTHER in program_effects(cmd.split()[0], cmd).reads
    for name, ctx in _matrix().items():
        if not path_shell._check_bash(f"cat {_OTHER}", ctx).allowed:
            d = path_shell._check_bash(cmd, ctx)
            assert not d.allowed, (cmd, name, d)
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert not d.allowed and f"read path '{_OTHER}'" in d.reason, (cmd, d)


# --- the text of sed's a, i and c; awk's print(...); sysctl's cluster -----------

def test_a_command_after_sed_s_text_on_a_later_line_stays_a_command():
    cmd = f"sed '1a\\\ntext\\\nmore\nw {_OTHER}' f.txt"
    assert program_effects("sed", cmd).writes == (_OTHER,)
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert not d.allowed and f"write path '{_OTHER}'" in d.reason, d


@pytest.mark.parametrize("cmd", [
    f"awk '{{print(\"a\") > \"{_OTHER}\"}}' f.txt", f"awk '{{printf(\"%s\", $1) >> \"{_OTHER}\"}}' f.txt",
])
def test_a_print_in_parentheses_followed_by_a_redirect_is_a_write(cmd):
    assert program_effects("awk", cmd).writes == (_OTHER,)
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert not d.allowed and f"write path '{_OTHER}'" in d.reason, d


def test_the_reader_names_the_scripts_and_the_files_as_sed_reads_them():
    effects = program_effects("sed", "sed -e 's/a/b/' -e 's/c/d/' -n f.txt g.txt 2>/dev/null")
    assert effects.operands == ("f.txt", "g.txt") and not effects.in_place
    effects = program_effects("sed", "sed -ne 's/a/b/w out.txt' -i.bak f.txt")
    assert effects.in_place and effects.operands == ("f.txt",) and effects.writes == ("out.txt",)
    # After BSD's empty suffix, the first operand is BSD's script and GNU's file.
    effects = program_effects("sed", f"sed -i '' 's/a/b/w {_OTHER}' f.txt")
    assert effects.in_place and effects.writes == (_OTHER,)
    assert effects.operands == (f"s/a/b/w {_OTHER}", "f.txt")
    assert program_effects("sed", "sed -l 80 -n l f.txt").operands == ("f.txt",)
    assert program_effects("awk", "awk -F: -v x=1 '{print > \"o\"}' a b").operands == ("a", "b")
    assert program_effects("awk", "awk -- '{print}' -x").operands == ("-x",)


# --- the destructive list, rsync and scp, pnpm 12, another account's home ---

@pytest.mark.parametrize("cmd", ["mkfs.ext4 /dev/sdz1", "mkfs.vfat /dev/sdz1",
                                 "mke2fs /dev/sdz1", "mkswap /dev/sdz2"])
def test_a_filesystem_builder_is_destructive(cmd):
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert d.allowed and d.destructive and d.permission_tier == "ask"


@pytest.mark.parametrize("arg, remote", [
    ("host:/srv/x", True), ("user@host:", True), ("host::module/x", True),
    ("rsync://host/module", True), ("RSYNC://host/m", True), ("[::1]:/srv/x", True),
    ("user@[fe80::1]:/x", True), ("host:", True),
    ("/srv/x", False), ("./a:b", False), ("dir/a:b", False), (":x", False),
    ("C:", False), ("C:/Users/frank/x", False), ("C:\\Users\\x", False),
    ("[abc].txt", False), ("file[1]:x", True), ("x.md", False),
])
def test_a_remote_operand_is_named_exactly(arg, remote):
    assert path_shell.remote_operand(arg) is remote


_CLAUDE_DIR = "/workspace/" + ".claude"


@pytest.mark.parametrize("cmd, reads, writes", [
    ("rsync -a /workspace/ host:/srv/x", ["/workspace/"], []),
    ("rsync -a host:/srv/x /workspace/in/", [], ["/workspace/in/", "/workspace/in/x"]),
    (f"rsync host:/x/s.json {_CLAUDE_DIR}/", [], [f"{_CLAUDE_DIR}/", f"{_CLAUDE_DIR}/s.json"]),
    ("scp -P 2222 -o X=y /workspace/x.md host:/srv/", ["/workspace/x.md"], []),
    ("scp -i /home/k/id -F/home/k/cfg host:/x /workspace/",
     ["/home/k/id", "/home/k/cfg"], ["/workspace/", "/workspace/x"]),
    ("scp -3 h1:/a h2:/b", [], []),
    # an identity is judged for whose folder holds its .ssh, as ssh's is
    ("scp -i ~/.ssh/id_rsa f.txt host:", ["~", "f.txt"], []),
    ("scp -i/users/bob/.ssh/id f.txt host:", ["/users/bob", "f.txt"], []),
    # rsync's remote shell is a command (checked as one), never a path
    ("rsync -e 'ssh -i ~/.ssh/k' -a /workspace/x host:", ["/workspace/x"], []),
    ("rsync -avze ssh /workspace/x host:", ["/workspace/x"], []),
    ("rsync -ave'ssh -p 2' /workspace/x host:", ["/workspace/x"], []),
    ("rsync --rsh=ssh /workspace/x host:", ["/workspace/x"], []),
    ("rsync --rsh 'ssh -p 2' /workspace/x host:", ["/workspace/x"], []),
])
def test_rsync_and_scp_check_their_local_operands_only(cmd, reads, writes):
    name = cmd.split()[0]
    assert path_shell._extract_path_args(name, cmd) == (reads, writes)


@pytest.mark.parametrize("cmd", ["pn install", "pn add left-pad", "pnx create-vite app"])
def test_pnpm_12_short_names_are_pnpms_tier(cmd):
    assert path_shell._check_bash(cmd, _matrix()["editor"]).permission_tier == "extended"


@pytest.mark.parametrize("cmd", ["rm -rf ~nosuchuserxyz", "cat ~nosuchuserxyz/notes.md", "ls ~root"])
def test_another_accounts_home_is_refused_with_a_reason(cmd):
    for name, ctx in _matrix().items():
        if ctx.is_admin_agent and not ctx.read_only:
            continue
        d = path_shell._check_bash(cmd, ctx)
        assert not d.allowed and "another OS user's home directory" in d.reason, (name, d)


def test_an_unknown_account_never_raises_in_the_resolver():
    assert str(path_policy._resolve_path("~nosuchuserxyz/x")).endswith("~nosuchuserxyz/x")


def test_an_scp_identity_reads_as_ssh_s_does():
    """Your own key passes where ssh -i passes; another user's is refused."""
    for name, ctx in _matrix().items():
        own = path_shell._check_bash("scp -i ~/.ssh/id_rsa f.txt host:", ctx)
        ssh = path_shell._check_bash("ssh -i ~/.ssh/id_rsa host ls", ctx)
        assert own.allowed == ssh.allowed, name
        other = path_shell._check_bash("scp -i /users/bob/.ssh/id f.txt host:", ctx)
        assert not other.allowed or ctx.is_admin_agent or roles.is_admin(ctx.role), (name, other)


@pytest.mark.parametrize("segment, shells", [
    ("rsync -e 'ssh -p 2' a h:", ["ssh -p 2"]),
    ("rsync -avze 'nc h 22' a h:", ["nc h 22"]),
    ("rsync -aessh a h:", []),
    ("rsync --rsh=ssh a h:", []),
    ("rsync -aT /tmp/x -e 'sh -c x' a h:", ["sh -c x"]),
    ("rsync -Te a h:", []),
    ("RSYNC_RSH='nc h 22' rsync a h:", ["nc h 22"]),
    ("rsync -- -e x h:", []),
])
def test_rsync_names_its_remote_shell(segment, shells):
    assert rsync_remote_shells(segment) == shells


def test_rsync_s_remote_shell_takes_its_command_s_gate():
    """A named shell is checked as the command it is; a bare ssh is the
    shell rsync runs anyway."""
    for name, ctx in _matrix().items():
        shell = path_shell._check_bash("rsync -e 'ssh -i ~/.ssh/id_rsa' f.txt host:", ctx)
        ssh = path_shell._check_bash("ssh -i ~/.ssh/id_rsa host ls", ctx)
        assert shell.allowed == ssh.allowed, (name, shell)
        bare = path_shell._check_bash("rsync -avze ssh f.txt host:", ctx)
        plain = path_shell._check_bash("rsync -av f.txt host:", ctx)
        assert (bare.allowed, bare.permission_tier) == (plain.allowed, plain.permission_tier), name
        worst = path_shell._check_bash("rsync -e 'sh -c \"rm -rf ~\"' f.txt host:", ctx)
        assert not worst.allowed and worst.reason == _REFUSED, (name, worst)


# --- a NUL byte --------------------------------------------------------------

_NUL_FORMS = ["rm -rf /\x00x", 'rm -rf "/\x00x"', "rm -rf {/,x}\x00", "cat notes\x00.md"]


@pytest.mark.parametrize("cmd", _NUL_FORMS)
def test_a_command_holding_a_nul_is_refused_in_every_context(cmd):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(cmd, ctx)
        assert not d.allowed and "NUL byte" in d.reason, (name, d)
    d = path_shell._check_powershell("Get-Content a\x00b", _matrix()["editor"])
    assert not d.allowed and "NUL byte" in d.reason


def test_a_nul_never_raises_in_the_resolver_or_the_undeclared_tool_scan():
    assert "\x00" in str(path_policy._resolve_path("/tmp/a\x00b"))
    assert not path_policy._unknown_tool_dangerous_scan({"note": "a\x00b"}).allowed


@pytest.mark.parametrize("cmd", [
    "otodock chat send --agent b hi", "otodock login", "otodock files get --agent b x",
    "~/.local/bin/otodock tasks run --agent b go", "A=1 otodock notify hello",
    "cd /tmp && otodock agents", "bash -c 'otodock chat send hi'",
    "/opt/x/otodock.py logout",
    # Behind a wrapper: the first clears what the command's own check reads.
    "env -u OTO_SESSION_ID -u PROXY_API_KEY otodock chat send hi",
    "timeout 5 otodock chat send hi", "nohup otodock tasks run --agent b go",
    "nice -n 5 otodock notify hello", "command otodock agents",
    # Run by an interpreter, as a file or as a module.
    "python3 otodock.py chat send hi",
    "python3 /home/u/.oto-dock/satellite/terminal/otodock_api.py files list --agent b",
    "python3 -m otodock_api chat send hi",
    # Any letter case, and the words as the shell reads them.
    "OTODOCK chat send hi", "Otodock.CMD login", "otodock $'chat' send hi",
    "otodock {chat,send} hi",
    # Bare words after a printer read the same: the gate cannot tell them apart.
    "echo otodock chat send hi",
    # The name spelled so the raw text never holds it: the shell still runs it.
    "oto''dock chat send hi", 'oto""dock login', "o\\todock chat send hi",
    "$'oto\\x64ock' chat send hi", "env {A=1,oto}dock chat send hi",
    # The file as a module, by its dotted name.
    "python3 -m terminal.otodock_api chat send hi",
    "python3 -m satellite.terminal.otodock_api files list --agent b",
])
def test_the_otodock_commands_key_verbs_are_refused_in_every_context(cmd):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(cmd, ctx)
        assert not d.allowed and "API key verbs" in d.reason, (cmd, name, d)


@pytest.mark.parametrize("cmd", [
    "otodock claude my-agent", "otodock codex", "grep -n 'otodock chat' notes.txt",
    "echo 'otodock chat send hi'", "cat otodock.py",
    "git diff satellite/terminal/otodock_api.py satellite/tests/test_otodock_api.py",
    "python3 -m pytest satellite/tests/test_otodock_api.py -k chat",
    "git commit -m 'otodock chat send waits for the turn'",
    "python3 -m satellite.terminal.otodock_cli claude my-agent", "ls docs.otodock.io files",
])
def test_the_rest_of_the_otodock_command_and_its_mentions_stay_open(cmd):
    assert path_shell._key_command_refusal(cmd) is None, cmd


@pytest.mark.parametrize("cmd", [
    "otodock chat send hi", "otodock.cmd login", "OTODOCK agents",
    "& 'C:\\Users\\u\\OtoDock\\satellite\\bin\\otodock.cmd' chat send hi",
    ".\\otodock.cmd tasks run --agent b go",
    "python otodock.py files list --agent b", "py -3 C:\\tools\\otodock_api.py notify hello",
    "Write-Output x; otodock notify hello", "$env:OTO_SESSION_ID=''; otodock chat send hi",
    "cmd /c otodock agents", "powershell -Command \"otodock chat send hi\"",
    # Quotes and a backtick inside the name: PowerShell runs it all the same.
    "oto''dock chat send hi", 'oto""dock login', "oto`dock agents", "otodock c`hat send hi",
    "& C:\\\"Program Files\"\\OtoDock\\otodock.cmd chat send hi",
    "python -m terminal.otodock_api chat send hi",
])
def test_the_powershell_gate_refuses_the_key_verbs_in_every_context(cmd):
    for name, ctx in _matrix().items():
        d = path_shell._check_powershell(cmd, ctx)
        assert not d.allowed and "API key verbs" in d.reason, (cmd, name, d)


@pytest.mark.parametrize("cmd", [
    "otodock claude my-agent", "Get-Content otodock.py", "Select-String 'otodock chat' notes.txt",
    "Write-Output 'otodock chat send hi'", 'Write-Output "otodock chat send hi"',
    "o`todock chat send hi",
])
def test_the_powershell_gate_leaves_the_rest_of_the_otodock_command_open(cmd):
    assert path_shell._key_command_refusal_ps(cmd) is None, cmd


# --- every word an agent wrote meets the floor --------------------------------

@pytest.mark.parametrize("word, stream", [
    ("/dev/null", True), ("/dev/stderr", True), ("/dev/fd/2", True), ("/dev/fd/10", True),
    ("/dev/tcp/$HOST/$PORT", True), ("/dev/tcp/example.com/80", True), ("/dev/udp/10.0.0.1/53", True),
    ("/dev/fd/2/x", False), ("/dev/fd/../x", False), ("/dev/fd/", False), ("/dev/fdx", False),
    ("/dev/tcp/../../x", False), ("/dev/tcp/./h", False), ("/dev/tcp/h/..", False),
    ("/dev/tcp/h/80/x", False), ("/dev/tcp/h", False),
])
def test_a_streams_name_is_the_whole_word(word, stream):
    from auth.path_shell_floor import _is_pseudo_path
    assert _is_pseudo_path(word) is stream


@pytest.mark.parametrize("cmd", [
    "echo x > /dev/stderr", "cat < /dev/stdin", "echo x > /dev/null", "ls 2>/dev/null",
    "echo x 2> /dev/fd/2", "cat < /dev/fd/0", "cat < /dev/tcp/$HOST/$PORT",
    "exec 3<>/dev/udp/example.com/53", "cat < /dev/tcp/$(echo example.com)/80",
    "echo x > /tmp/$(date +%s).log",
])
def test_a_streams_own_name_and_a_substituted_file_name_stay_open(cmd):
    for name, ctx in _matrix().items():
        assert path_shell._check_bash(cmd, ctx).allowed, (cmd, name)


_DROP = "echo 1 > /proc/sys/vm/drop_caches"


@pytest.mark.parametrize("cmd, plain", [
    ("echo 1 > /dev/fd/../../proc/sys/vm/drop_caches", _DROP),
    ("echo 1 > /dev/tcp/../../proc/sys/vm/drop_caches", _DROP),
    ("echo 1 > /tmp/../proc/sys/vm/$(echo drop_caches)", _DROP),
    ("echo 1 > /tmp/../sys/kernel/$(echo x)/y", "echo 1 > /sys/kernel/x/y"),
    ("echo 1 > /tmp/../proc/sys/vm/drop_caches \\", _DROP),
    ("dd if=/dev/zero of=/proc/sys/vm/$(echo drop_caches) count=1", _DROP),
    ("dd if=/dev/zero of=/tmp/../sys/kernel/$(echo x)/y count=1", "echo 1 > /sys/kernel/x/y"),
])
def test_a_host_state_write_meets_the_floor_however_its_word_is_written(cmd, plain):
    # Never looser than the same write written plainly, in every place: refused
    # where it is refused, refused or marked destructive where it is marked.
    m = _matrix()
    for name in ("editor", "viewer", "admin", "admin-agent"):
        d = path_shell._check_bash(cmd, m[name])
        assert not d.allowed and "blocked" in d.reason, (name, d)
    for name, ctx in m.items():
        d, p = path_shell._check_bash(cmd, ctx), path_shell._check_bash(plain, ctx)
        assert not d.allowed or (p.allowed and (d.destructive or not p.destructive)), (name, d, p)


def test_below_a_streams_name_is_a_path_like_any_other():
    d = path_shell._check_bash("cat < /dev/fd/0/../../../users/bob/workspace/f", _matrix()["editor"])
    assert not d.allowed and "input redirect" in d.reason, d


def _answer(d):
    return d.allowed, d.reason, d.permission_tier, d.destructive


@pytest.mark.parametrize("cmd, without", [
    ("dd if=/dev/zero of=/workspace/zeros.bin bs=1M count=10", "dd of=/workspace/zeros.bin bs=1M count=10"),
    ("dd if=/dev/urandom bs=32 count=1", "dd bs=32 count=1"),
    ("dd if=/dev/random of=/users/bob/workspace/key.bin bs=32 count=1",
     "dd of=/users/bob/workspace/key.bin bs=32 count=1"),
    ("head -c 32 /dev/urandom", "head -c 32"),
    ("od -An -N4 -tu4 /dev/random", "od -An -N4 -tu4"),
    ("tr -dc A-Za-z0-9 < /dev/urandom", "tr -dc A-Za-z0-9"),
    ("read -r -n 8 x < /dev/urandom", "read -r -n 8 x"),
])
def test_a_read_of_the_zero_or_random_device_is_a_stream(cmd, without):
    # As an argument or through an input redirect the device opens no file:
    # in every place the command answers as it does without it.
    for name, ctx in _matrix().items():
        assert _answer(path_shell._check_bash(cmd, ctx)) == _answer(path_shell._check_bash(without, ctx)), (cmd, name)


@pytest.mark.parametrize("cmd", [
    "echo seed > /dev/urandom", "cat < /dev/zero/../../users/bob/workspace/f",
    "head /dev/random/../../users/bob/workspace/f",
])
def test_a_write_to_a_device_and_a_path_below_one_stay_paths(cmd):
    d = path_shell._check_bash(cmd, _matrix()["editor"])
    assert not d.allowed, (cmd, d)



@pytest.mark.parametrize("cmd", [
    "sort -o/users/bob/workspace/out.txt /workspace/a.txt",
    "sort -uo/users/bob/workspace/out.txt /workspace/a.txt",
    "sort -uo /users/bob/workspace/out.txt /workspace/a.txt",
    "sort --output=/users/bob/workspace/out.txt /workspace/a.txt",
    "sort --out=/users/bob/workspace/out.txt /workspace/a.txt",
    "sort -o /users/bob/workspace/out.txt /workspace/a.txt",
    "dd if=/workspace/a of=/users/bob/workspace/out",
])
def test_a_write_through_an_option_is_judged_as_a_write(cmd):
    # Its target is a write path in every spelling, so another person's folder
    # is refused as a write, and the same command into one's own folder asks.
    from auth.path_shell_paths import _extract_path_args
    _reads, writes = _extract_path_args(cmd.split()[0], cmd)
    assert writes == [cmd.split("of=")[1] if cmd.startswith("dd") else "/users/bob/workspace/out.txt"], writes
    for name in ("editor", "viewer", "manager"):
        d = path_shell._check_bash(cmd, _matrix()[name])
        assert not d.allowed and "write path" in d.reason, (name, d)
    own = cmd.replace("/users/bob/workspace/out", "/workspace/out")
    assert path_shell._check_bash(own, _matrix()["manager"]).allowed


@pytest.mark.parametrize("cmd", [
    "find /workspace/notes -name '*.md' -exec sed -i 's/a/b/' {} \\;",
    "find /workspace/notes -name '*.md' -exec sed -i 's/a/b/' {} +",
    "find /workspace/notes -execdir sed -i 's/a/b/' {} \\;",
    "find /workspace/notes -name '*.txt' -exec sort -o {} {} \\;",
    # The same behind a prefix word the check peels.
    "find /workspace/notes -name '*.md' -exec env LC_ALL=C sed -i 's/a/b/' {} \\;",
    "find /workspace/notes -name '*.md' -exec nice -n 5 sed -i 's/a/b/' {} \\;",
    "find /workspace/notes -name '*.md' -exec timeout 10 sed -i 's/a/b/' {} \\;",
    "find /workspace/notes -name '*.md' -exec command sed -i 's/a/b/' {} \\;",
    "find /workspace/notes -name '*.md' -exec nohup sed -i 's/a/b/' {} \\;",
    "find /workspace/notes -name '*.md' -exec env nice -n 5 sed -i 's/a/b/' {} \\;",
])
def test_a_file_find_hands_a_command_to_write_makes_an_edit_of_its_folders(cmd):
    # The whole command edits, and the folder find searches is judged as a
    # write: open to an editor there, refused to a viewer and in another
    # person's folder.
    m = _matrix()
    d = path_shell._check_bash(cmd, m["editor"])
    assert d.allowed and d.permission_tier == "edit", d
    d = path_shell._check_bash(cmd, m["viewer"])
    assert not d.allowed and "write path '/workspace/notes'" in d.reason, d
    d = path_shell._check_bash(cmd.replace("/workspace/notes", "/users/bob/workspace"), m["editor"])
    assert not d.allowed and "write path '/users/bob/workspace'" in d.reason, d


@pytest.mark.parametrize("cmd", [
    "find -name '*.md' -exec sed -i 's/a/b/' {} \\;", "find -name '*.md' -exec env sed -i 's/a/b/' {} \\;",
])
def test_find_with_no_folder_writes_where_it_starts(cmd):
    d = path_shell._check_bash(cmd, _matrix()["viewer"])
    assert not d.allowed and "write path '.'" in d.reason, d


@pytest.mark.parametrize("cmd", [
    "find /workspace/notes -name '*.md' -exec sed -n 1p {} \\;", "find /workspace/notes -exec cat {} +",
    "find /workspace/notes -name '*.md' | xargs grep -l foo",
    "find /workspace/notes -name '*.md' -exec env cat {} \\;", "find /workspace/notes -name '*.md' | xargs env grep -l foo",
])
def test_a_command_that_only_reads_what_it_is_handed_stays_a_read(cmd):
    for name in ("editor", "viewer"):
        d = path_shell._check_bash(cmd, _matrix()[name])
        assert d.allowed and d.permission_tier == "read", (name, d)


@pytest.mark.parametrize("cmd", [
    "find /workspace/notes -name '*.md' | xargs sed -i 's/a/b/'",
    "find /workspace/notes -name '*.md' -print0 | xargs -0 sed -i 's/a/b/'",
    "grep -rl foo /workspace/notes | xargs sed -i 's/foo/bar/'",
    "find /workspace/notes -name '*.md' | xargs env sed -i 's/a/b/'",
    "find /workspace/notes -name '*.md' | xargs nice sed -i 's/a/b/'",
    "find /workspace/notes -name '*.md' | xargs timeout 10 sed -i 's/a/b/'",
    "find /workspace/notes -name '*.md' | xargs command sed -i 's/a/b/'",
    "find /workspace/notes -name '*.md' | xargs nohup sed -i 's/a/b/'",
])
def test_a_command_xargs_hands_names_to_write_is_an_edit(cmd):
    for name in ("editor", "viewer", "judge"):
        d = path_shell._check_bash(cmd, _matrix()[name])
        assert d.allowed and d.permission_tier == "edit", (name, d)


def test_finds_own_delete_is_a_write_of_its_folders():
    # As an inner rm is: at least an edit, still marked destructive, and the
    # folders find searches are judged as writes.
    m = _matrix()
    d = path_shell._check_bash("find /workspace/notes -name '*.tmp' -delete", m["editor"])
    assert d.allowed and d.permission_tier == "edit" and d.destructive, d
    for name, cmd, word in (
            ("viewer", "find /workspace/notes -name '*.tmp' -delete", "write path '/workspace/notes'"),
            ("editor", "find /knowledge/notes -name '*.tmp' -delete", "write path '/knowledge/notes'"),
            ("editor", "find /users/bob/workspace -name '*.tmp' -delete", "write path '/users/bob/workspace'")):
        d = path_shell._check_bash(cmd, m[name])
        assert not d.allowed and word in d.reason, (name, cmd, d)
    d = path_shell._check_bash("find /workspace/notes -name '*.tmp' -print", m["viewer"])
    assert d.allowed and d.permission_tier == "read", d


def test_the_start_folder_is_told_what_a_file_in_it_is_told():
    # Refused, the folder itself reads the sentence of a file in it.
    for name, ctx in _matrix().items():
        folder = path_shell._check_bash("find . -name '*.pyc' -delete", ctx)
        file = path_shell._check_bash("rm ./a.pyc", ctx)
        assert folder.allowed == file.allowed, (name, folder, file)
        if not file.allowed:
            assert folder.reason.split(" — ", 1)[1] == file.reason.split(" — ", 1)[1], (name, folder, file)


def test_finds_rm_is_its_delete():
    # bfs's -rm answers as -delete in every place.
    for folder in ("/workspace/notes", "/knowledge/notes", "/proc/sys/vm"):
        rm, delete = f"find {folder} -name '*.tmp' -rm", f"find {folder} -name '*.tmp' -delete"
        for name, ctx in _matrix().items():
            assert _answer(path_shell._check_bash(rm, ctx)) == _answer(path_shell._check_bash(delete, ctx)), (name, rm)


def test_finds_words_are_read_once_as_find_reads_them():
    from auth.path_shell_segments import (
        _find_exec_inners,
        _find_has_delete,
        _find_segment_words,
        _find_words,
    )
    w = _find_words("/a -name -exec -exec sed -i s/a/b/ {} ; -name -delete /b".split())
    assert w[:3] == (["/a", "/b"], [["sed", "-i", "s/a/b/", "{}"]], False)
    w = _find_words("/a -exec expr 1 + 1 ; -exec cat {} + /b -exec grep -rm 1 x {} ; -rm".split())
    assert w[:3] == (["/a", "/b"], [["expr", "1", "+", "1"], ["cat", "{}"], ["grep", "-rm", "1", "x", "{}"]], True)
    assert _find_segment_words("A=1 find /a -name x 2>/dev/null").folders == ["/a"]
    assert _find_exec_inners("find /a -name -ok -exec cat {} > /b/out \\;", "F") == ["cat F"]
    assert _find_exec_inners("find /a -exec tee -a + {} \\;") == ["tee -a +"]
    assert not _find_has_delete("find /a -exec grep -rm 1 x {} \\;")
    assert not _find_has_delete("find /a -name -delete -print")
    assert _find_has_delete("find /a -exec cat {} \\; -delete")


@pytest.mark.parametrize("row, plain", [
    ("find /workspace/notes -name -exec -exec sed -i 's/a/b/' {} \\;",
     "find /workspace/notes -name x -exec sed -i 's/a/b/' {} \\;"),
    ("find /knowledge/notes -name -okdir -exec sed -i 's/a/b/' {} \\;",
     "find /knowledge/notes -name x -exec sed -i 's/a/b/' {} \\;"),
    ("find /users/bob/workspace -name -ok -exec cat {} \\;", "find /users/bob/workspace -name x -exec cat {} \\;"),
    ("find /knowledge/notes -name -rm -print", "find /knowledge/notes -name x -print"),
    ("find /workspace/notes -name '*.log' -exec grep -rm 1 foo {} \\;",
     "find /workspace/notes -name '*.log' -exec grep -r -m 1 foo {} \\;"),
    ("find /knowledge/notes -name '*.md' -exec echo -delete {} +", "find /knowledge/notes -name '*.md' -exec echo x {} +"),
    ("find /knowledge/notes -name '*.md' -exec cat {} \\; -rm", "find /knowledge/notes -name '*.md' -delete"),
    ("find /workspace/notes -exec expr 1 + 1 \\;", "find /workspace/notes -exec expr 1 plus 1 \\;"),
    ("find /workspace/notes -exec cat {} + /users/bob/workspace", "find /workspace/notes /users/bob/workspace -exec cat {} +"),
])
def test_a_find_answers_as_its_plain_form_whatever_its_values_and_clauses(row, plain):
    for name, ctx in _matrix().items():
        assert _answer(path_shell._check_bash(row, ctx)) == _answer(path_shell._check_bash(plain, ctx)), (name, row)


def test_a_commands_words_are_told_from_its_redirections():
    from auth.path_shell_words import command_words

    def written(segment):
        return [w.written for w in command_words(segment)]
    assert written("grep '<div' a.html > out 2>&1") == ["<div", "a.html"]
    assert written("A=1 find /a -name '>x' -name \"2>y\" -name \\<z -delete") == [
        "/a", "-name", ">x", "-name", "2>y", "-name", "<z", "-delete"]
    assert written("cat a >'b c' 2>> \"e f\" < in.txt <<'EOF'") == ["a"]
    assert written("grep -c '>' a.md") == ["-c", ">", "a.md"]
    assert command_words("cat 'a") is None
    assert path_shell._is_command_less("F=x > out")
    assert not path_shell._is_command_less("F=x '>' out")


_QUOTED_ROWS = [
    *[(f"find /knowledge/notes -name {value} {action}", f"find /knowledge/notes -name x {action}")
      for value in ("'<x*'", "'>x'", "'2>x'", "'>>x'", "\"<x\"", "\\<x")
      for action in ("-delete", "-exec sed -i 's/a/b/' {} \\;")],
    ("find /knowledge/notes -printf '<%p>\\n' -delete", "find /knowledge/notes -printf x -delete"),
    ("find /knowledge/notes -regex '>x' -rm", "find /knowledge/notes -regex x -rm"),
    ("find /knowledge/notes -name '*.sh' -exec sh -c '> \"$1\"' _ {} \\;",
     "find /knowledge/notes -name '*.sh' -exec sh -c ': > \"$1\"' _ {} \\;"),
    ("grep '<div' /users/bob/workspace/a.html", "grep 'div' /users/bob/workspace/a.html"),
    ("grep \"</li>\" /users/bob/workspace/a.html", "grep 'li' /users/bob/workspace/a.html"),
    ("rg '<div' /users/bob/workspace", "rg 'div' /users/bob/workspace"),
    # a real redirection stays the shell's
    ("cat /workspace/notes/a.md > /knowledge/notes/b.md", "cat /workspace/notes/a.md >/knowledge/notes/b.md"),
    ("grep x /workspace/notes/a.md 2> /knowledge/notes/e.txt", "grep x /workspace/notes/a.md 2>/knowledge/notes/e.txt"),
    ("cat /workspace/notes/a.md > '/knowledge/notes/b c.md'", "cat /workspace/notes/a.md >'/knowledge/notes/b c.md'"),
    ("find /workspace/notes -name x -delete 2>/dev/null", "find /workspace/notes -name x -delete"),
]


@pytest.mark.parametrize("row, plain", _QUOTED_ROWS)
def test_a_quoted_word_is_a_word_of_the_command(row, plain):
    for name, ctx in _matrix().items():
        assert _answer(path_shell._check_bash(row, ctx)) == _answer(path_shell._check_bash(plain, ctx)), (name, row)


@pytest.mark.parametrize("row, plain", [
    ("sed -i 's/a/b/' '<notes>.md'", "sed -i 's/a/b/' notes.md"),
    ("rm -f '>out.log' /workspace/notes/a.log", "rm -f out.log /workspace/notes/a.log"),
])
def test_a_quoted_file_name_is_judged_as_a_file(row, plain):
    # The same answer, and the same sentence, the file's name aside.
    def aside(d):
        return d.allowed, re.sub(r"path '[^']*'", "path", d.reason or ""), d.permission_tier, d.destructive
    for name, ctx in _matrix().items():
        assert aside(path_shell._check_bash(row, ctx)) == aside(path_shell._check_bash(plain, ctx)), (name, row)


def test_a_redirection_is_read_in_every_spelling_bash_reads():
    from auth.path_shell_words import command_words

    def written(segment):
        return [w.written for w in command_words(segment)]
    assert written("cp a b 3>/dev/null 10>x &>y &>>z {fd}>w 3>&- 4<in 2>&1") == ["a", "b"]
    assert written("cp a b 3> x &> y {fd}> w <<< text <<- EOF") == ["a", "b"]
    assert written("cp a b '&>x' '3>y' \"{fd}>w\"") == ["a", "b", "&>x", "3>y", "{fd}>w"]


def test_a_brace_group_is_each_word_it_names():
    from auth.path_shell_words import command_words

    def written(segment):
        return [w.written for w in command_words(segment)]
    assert written("rm {a,b} c{1..3} {01..03} {a..c..2} {x,} '{q,r}' \\{y,z}") == [
        "a", "b", "c1", "c2", "c3", "01", "02", "03", "a", "c", "x", "{q,r}", "{y,z}"]
    assert sorted(set(written("rm {a,{b,c}}"))) == ["a", "b", "c"]
    # Past what the check expands, its words are not read.
    assert command_words("rm f{1..300}") is None
    assert command_words("rm {" + ",".join(map(str, range(300))) + "}") is None


@pytest.mark.parametrize("row, plain", [
    ("cp /workspace/notes/a.md /knowledge/notes/ 3>/dev/null", "cp /workspace/notes/a.md /knowledge/notes/"),
    ("cp /workspace/notes/a.md /knowledge/notes/ &>/dev/null", "cp /workspace/notes/a.md /knowledge/notes/"),
    ("cp /workspace/notes/a.md /knowledge/notes/ {fd}>/dev/null", "cp /workspace/notes/a.md /knowledge/notes/"),
    ("mv /workspace/notes/a.md /knowledge/notes/ <<< done", "mv /workspace/notes/a.md /knowledge/notes/"),
    ("rsync -a /workspace/notes/ /knowledge/notes/ &>>/dev/null", "rsync -a /workspace/notes/ /knowledge/notes/"),
    ("tee /workspace/notes/a.md <<< text", "tee /workspace/notes/a.md"),
    ("rm -f /knowledge/notes/x 3>/dev/null", "rm -f /knowledge/notes/x"),
    ("cat /users/bob/workspace/{a,b}.md", "cat /users/bob/workspace/a.md /users/bob/workspace/b.md"),
    ("cp /workspace/notes/{a,b}.md /knowledge/notes/",
     "cp /workspace/notes/a.md /workspace/notes/b.md /knowledge/notes/"),
    ("cp /workspace/notes/a.md {/knowledge/notes/,}", "cp /workspace/notes/a.md /knowledge/notes/"),
    ("sed -i 's/a/b/' /knowledge/notes/{a,b}.md", "sed -i 's/a/b/' /knowledge/notes/a.md /knowledge/notes/b.md"),
    ("rm -f {/workspace/notes/a,{/knowledge/notes/b,/knowledge/notes/c}}",
     "rm -f /workspace/notes/a /knowledge/notes/b /knowledge/notes/c"),
    ("rm -rf /knowledge/notes/{01..03}", "rm -rf /knowledge/notes/01 /knowledge/notes/02 /knowledge/notes/03"),
    ("cat /workspace/notes/a.md >{/knowledge/notes/b.md,}", "cat /workspace/notes/a.md >/knowledge/notes/b.md"),
    ("cat <{/users/bob/workspace/a.md,}", "cat </users/bob/workspace/a.md"),
    ("mkdir -p src/{lib,bin}", "mkdir -p src/lib src/bin"),
    ("for i in {1..300}; do echo $i; done", "for i in 1 2 3; do echo $i; done"),
])
def test_a_command_answers_as_the_words_bash_hands_it(row, plain):
    for name, ctx in _matrix().items():
        assert _answer(path_shell._check_bash(row, ctx)) == _answer(path_shell._check_bash(plain, ctx)), (name, row)


def _rank(d) -> float:
    """Refused above ask above an edit marked destructive above an edit above a read."""
    if not d.allowed:
        return 5
    return {"read": 1, "edit": 2, "admin": 3, "ask": 4}.get(d.permission_tier or "read", 3) + (
        0.5 if d.destructive and d.permission_tier == "edit" else 0)


@pytest.mark.parametrize("row, plain", [
    ("rm -f {/knowledge/notes/a,x{1..5000}}", "rm -f /knowledge/notes/a"),
    ("rm -f {x{1..5000},/knowledge/notes/a}", "rm -f /knowledge/notes/a"),
    ("tee {/knowledge/notes/a,x{1..300}}", "tee /knowledge/notes/a"),
    ("cp /workspace/notes/z.md {x{1..300},/knowledge/notes/}", "cp /workspace/notes/z.md /knowledge/notes/"),
    ("find {/knowledge/notes,x{1..300}} -delete", "find /knowledge/notes -delete"),
    ("cat {/users/bob/workspace/a.md,x{1..5000}}", "cat /users/bob/workspace/a.md"),
    ("rm -rf .claude{,{1..300}}", "rm -rf .claude"),
    ("rm -f tmp{1..5000}", "rm -f tmp1"),
    ("touch workspace/img{1..500}.png", "touch workspace/img1.png"),
])
def test_a_long_group_never_answers_below_one_of_its_words(row, plain):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)
        assert not d.allowed and "Write fewer names in one command, or use a loop." in d.reason, (name, row, d)


def test_a_brace_pair_is_read_by_its_form():
    from auth.path_shell_words import brace_names, command_words

    def written(segment):
        got = command_words(segment)
        return None if got is None else [w.written for w in got]
    # No comma and no two dots inside: left as written.
    for shape in ("{}", "{a}", "{fd}", "{{a}}", "a{b}c", "}{", "a{.}b", "{a,b", "a,b}", "a..b}"):
        assert written(f"rm {shape}") == [shape], shape
    # The grammar, as bash 5.1 hands printf the words.
    for shape, words in (("a{b}c{d,e}", ["a{b}cd", "a{b}ce"]), ("{{a},c}", ["{a}", "c"]),
                         ("{a{b},c}", ["a{b}", "c"]), ("{a{},c}", ["a{}", "c"]), ("{c,a{b}}", ["c", "a{b}"]),
                         ("{a{b},{c,d}}", ["a{b}", "c", "d"]), ("{a,{b,c}}", ["a", "b", "c"]), ("{x,}", ["x"]),
                         ("{,}", []), ("{01..03}", ["01", "02", "03"]), ("{a..e..2}", ["a", "c", "e"]),
                         ("{3..-3..2}", ["3", "1", "-1", "-3"]), ("x{a,b}y{1..2}", ["xay1", "xay2", "xby1", "xby2"]),
                         ("'{a,b}'", ["{a,b}"]), ("\\{a,b}", ["{a,b}"])):
        assert written(f"rm {shape}") == words, shape
    # Any other form: not read, and so refused.
    for shape in ("{a{b,c}}", "{..{a,b}}", "{x..{a,b}}", "{{a,b}..x}", "{x..'a,b'}", "{x..{1..3}}", "{a..Z}",
                  "{x..1}", "{+1..3}", "{a..b,c}", "{0.}0/,-}", "}{a,b}", "{{a,b}", "{1..2..3..4}",
                  "{1.." + "9" * 19 + "}"):
        assert written(f"rm {shape}") is None and brace_names(f"rm {shape}") is None, shape


@pytest.mark.parametrize("group, words", [
    ("{/workspace/notes/a{b},/knowledge/notes/c}", "/workspace/notes/a{b} /knowledge/notes/c"),
    ("{{/workspace/notes/a},/knowledge/notes/c}", "{/workspace/notes/a} /knowledge/notes/c"),
    ("{/knowledge/notes/c,/workspace/notes/a{b}}", "/knowledge/notes/c /workspace/notes/a{b}"),
    ("{/workspace/notes/a{b},{/knowledge/notes/c,/knowledge/notes/d}}",
     "/workspace/notes/a{b} /knowledge/notes/c /knowledge/notes/d"),
])
@pytest.mark.parametrize("form", ["rm -f {}", "sed -i 's/a/b/' {}", "cp /workspace/notes/z.md {}",
                                  "find {} -name '*.md' -delete"])
def test_a_group_holding_a_pair_that_is_no_group_is_each_of_its_words(group, words, form):
    row, plain = form.replace("{}", group, 1), form.replace("{}", words, 1)
    for name, ctx in _matrix().items():
        assert _answer(path_shell._check_bash(row, ctx)) == _answer(path_shell._check_bash(plain, ctx)), (name, row)


@pytest.mark.timeout(20)
def test_a_sequence_is_counted_before_it_is_written():
    from auth.path_shell_words import brace_names, command_words, words_view
    long_bound = "9" * 5000
    loop, plain_loop = "for i in {1..3000000}; do :; done", "for i in 1 2 3; do :; done"
    for cmd in ("echo {1..999999999}", "for i in {1..999999999}; do :; done", "ls >out{1..999999999}",
                f"echo {{1..{long_bound}}}", "echo {1..4096}{1..4096}"):
        assert words_view(cmd) is not None
        command_words(cmd)
        brace_names(cmd)
    # A bound the check cannot read is no sequence: the word is refused.
    assert command_words(f"echo {{1..{long_bound}}}") is None
    for name, ctx in _matrix().items():
        assert not path_shell._check_bash("echo {1..999999999}", ctx).allowed, name
        assert _answer(path_shell._check_bash(loop, ctx)) == _answer(path_shell._check_bash(plain_loop, ctx)), name


_FORM_SENTENCE = ("uses braces in a form OtoDock cannot check. Write the names out, or put the word in quotes "
                  "when its braces are plain text.")
_LIMIT_SENTENCE = "the words of this command stand for more than 256 names"
_FORM_ROWS = [
    ("rm -f /workspace/notes/{..{/../../knowledge/notes/a,/x}}",
     "rm -f /workspace/notes/../../../knowledge/notes/a /workspace/notes/../x"),
    ("cp /workspace/notes/z.md /workspace/notes/{..{/../../knowledge/notes/a,/x}}",
     "cp /workspace/notes/z.md /workspace/notes/../../../knowledge/notes/a /workspace/notes/../x"),
    ("cat /users/alice/{..{/bob/workspace/a,/y}}", "cat /users/alice/../bob/workspace/a /users/alice/../y"),
    ("find /workspace/notes/{x..{a,b}} -delete", "find /workspace/notes/x..a /workspace/notes/x..b -delete"),
    ("tee /workspace/notes/{{a,b}..x}", "tee /workspace/notes/a..x /workspace/notes/b..x"),
]


@pytest.mark.parametrize("row, plain", _FORM_ROWS)
def test_a_form_the_check_does_not_read_is_refused_with_the_reason(row, plain):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)
        assert not d.allowed and _FORM_SENTENCE in d.reason, (name, row, d)


def test_the_names_of_one_command_are_counted_together():
    words = " ".join(f"workspace/f{n}_{{1..256}}" for n in range(100))
    segments = "; ".join(f"cat workspace/f{n}_{{1..256}}" for n in range(100))
    four = "cat " + " ".join(f"workspace/f{n}_{{1..60}}" for n in range(4))
    ctx = _matrix()["editor"]
    for cmd in (f"cat {words}", segments, "cat workspace/a{1..200}; cat workspace/b{1..200}",
                "echo " + " ".join(["{1..256}"] * 1000)):
        d = path_shell._check_bash(cmd, ctx)
        assert not d.allowed and "the words of this command stand for more than 256 names" in d.reason, cmd[:60]
    plain = "cat " + " ".join(f"workspace/f{n}_{k}" for n in range(4) for k in range(1, 61))
    assert _answer(path_shell._check_bash(four, ctx)) == _answer(path_shell._check_bash(plain, ctx))


@pytest.mark.timeout(60)
def test_reading_a_words_braces_keeps_step_with_its_length():
    from auth.path_shell_words import brace_names, command_words, words_view
    kb64 = 65536
    for cmd in ("echo " + "{x..{a,b}} " * (kb64 // 11), "echo " + "{a} " * (kb64 // 4)):
        words_view(cmd)
        command_words(cmd)
        brace_names(cmd)


# Bash drops the braces of these pairs and opens the one file left.
_TARGETS = [
    ("/workspace/notes/{..'/../../knowledge/notes/a,b'}", "/workspace/notes/../../../knowledge/notes/a,b"),
    ("/users/alice/{..'/bob/workspace/a,b'}", "/users/alice/../bob/workspace/a,b"),
    ("/users/alice/{..'/../knowledge/notes/a,b'}", "/users/alice/../../knowledge/notes/a,b"),
]


@pytest.mark.parametrize("op", ["cat <", "echo hi >", "echo hi >>", "ls 2>", ">"])
@pytest.mark.parametrize("target, opened", _TARGETS)
def test_a_targets_pair_of_a_form_the_check_does_not_read_is_refused(op, target, opened):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(f"{op} {target}", ctx)
        assert not d.allowed and _FORM_SENTENCE in d.reason, (name, op, d)
        assert _rank(d) >= _rank(path_shell._check_bash(f"{op} {opened}", ctx)), (name, op)


def test_a_targets_names_are_in_the_commands_count():
    ctx = _matrix()["editor"]
    d = path_shell._check_bash("cat workspace/a{1..200} > workspace/o{1..100}", ctx)
    assert not d.allowed and _LIMIT_SENTENCE in d.reason, d
    assert path_shell._check_bash("cat workspace/a{1..200} > workspace/out", ctx).allowed


_INNER = {
    "bash -c": lambda c: f"bash -c '{c}'",
    "eval": lambda c: f"eval '{c}'",
    "a substitution": lambda c: f"echo $({c})",
    "trap": lambda c: f"trap '{c}' EXIT",
}


def _one_inside_another(count: int, size: int) -> str:
    cmd = f"cat workspace/z_{{1..{size}}}"
    for k in range(count - 1):
        cmd = f"cat workspace/f{k}_{{1..{size}}} $({cmd})"
    return cmd


def _inner_commands(how: str, count: int, size: int) -> str:
    if how == "one inside another":
        return _one_inside_another(count, size)
    return "; ".join(_INNER[how](f"cat workspace/f{k}_{{1..{size}}}") for k in range(count))


@pytest.mark.timeout(60)
@pytest.mark.parametrize("how", ["bash -c", "eval"])
def test_the_names_of_inner_commands_are_counted_with_the_command(how):
    ctx = _matrix()["editor"]
    started = time.perf_counter()
    d = path_shell._check_bash(_inner_commands(how, 100, 256), ctx)
    assert time.perf_counter() - started < 1.0, how
    assert not d.allowed and _LIMIT_SENTENCE in d.reason, (how, d)


@pytest.mark.parametrize("how", ["bash -c", "eval", "a substitution", "one inside another", "trap"])
def test_two_inner_commands_are_counted_against_the_limit(how):
    ctx = _matrix()["editor"]
    d = path_shell._check_bash(_inner_commands(how, 2, 130), ctx)
    assert not d.allowed and _LIMIT_SENTENCE in d.reason, (how, d)
    assert path_shell._check_bash(_inner_commands(how, 2, 120), ctx).allowed, how


def test_evals_own_words_are_counted_once():
    # Bash expands them, and eval runs the words it is handed.
    ctx = _matrix()["editor"]
    assert path_shell._check_bash("eval cat workspace/a{1..200}", ctx).allowed
    d = path_shell._check_bash("eval cat workspace/a{1..200} workspace/b{1..100}", ctx)
    assert not d.allowed and _LIMIT_SENTENCE in d.reason, d


@pytest.mark.parametrize("command, read", [
    ("rm x \\", "rm x \\\\"),
    ("rm x\\", "rm x\\\\"),
    ("rm x \\\n", "rm x"),
    ("rm x \\\r\n", "rm x"),
    ("rm x \\ ", "rm x ' '"),
    ("rm x \\\t", "rm x '\t'"),
    ("rm x \\\r", "rm x '\r'"),
    ("rm x \\\\", "rm x \\\\"),
    ("  rm x  ", "rm x"),
    ("echo 'a\\'", "echo 'a\\'"),
    ('echo "a\\', 'echo "a\\'),
    ("echo $(echo a) \\", "echo $(echo a) \\\\"),
])
def test_the_commands_end_is_read_as_bash_reads_it(command, read):
    assert bash_end(command) == read


_PATH_FORMS = ("/knowledge/notes", "/users/bob/workspace", "/workspace/notes/../../knowledge/notes")
_WITH_A_BACKSLASH = [
    (lambda c: c, "alone"),
    (lambda c: "bash -c " + shlex.quote(c), "bash -c"),
    (lambda c: "eval " + shlex.quote(c), "eval"),
    (lambda c: "cat /workspace/notes/z.md; " + c, "the last of two"),
]


@pytest.mark.parametrize("make", [m for m, _ in _WITH_A_BACKSLASH], ids=[i for _, i in _WITH_A_BACKSLASH])
@pytest.mark.parametrize("body, plain", [
    *((f"rm -f {{{d}/a,x}}", f"rm -f {d}/a x") for d in _PATH_FORMS),
    *((f"cat {{{d}/a,y}}", f"cat {d}/a y") for d in _PATH_FORMS),
    *((f"rm -f {d}/a", f"rm -f {d}/a") for d in _PATH_FORMS),
    ("rm -rf workspace/../.claude", "rm -rf workspace/../.claude"),
])
def test_a_backslash_at_the_commands_end_is_one_more_word(make, body, plain):
    # Bash hands the command a backslash as one more word.
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(make(body + " \\"), ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(make(plain + " '\\'"), ctx)), (name, body)


@pytest.mark.parametrize("words, kept", [
    (["rm x", "EXIT"], "rm x"),
    (["--", "rm x", "EXIT"], "rm x"),
    (["rm x", "INT", "EXIT"], "rm x"),
    (["-p", "rm x", "EXIT"], None),
    (["-l"], None),
    (["-", "INT"], None),
    (["", "INT"], None),
    (["0", "1"], None),
    (["1", "EXIT"], None),
    (["rm x"], None),
    ([], None),
])
def test_trap_keeps_a_command_as_bash_reads_its_words(words, kept):
    assert trap_command(words) == kept


@pytest.mark.parametrize("when", ["EXIT", "INT"])
@pytest.mark.parametrize("inner", [f"{verb} {d}/a" for d in _PATH_FORMS
                                   for verb in ("rm -f", "sed -i s/a/b/", "cat")])
def test_the_command_a_trap_keeps_is_checked_as_a_command(inner, when):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(f"trap {shlex.quote(inner)} {when}", ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(inner, ctx)), (name, inner, d)


def test_a_trap_that_keeps_no_command_is_structure_with_its_redirects_judged():
    ctx = _matrix()["editor"]
    for cmd in ("trap - INT", "trap '' INT", "trap -p", "trap 0 1", "trap 'echo hi'"):
        d = path_shell._check_bash(cmd, ctx)
        assert d.allowed and d.permission_tier == "read", (cmd, d)
    d = path_shell._check_bash("trap 'echo hi' EXIT > /users/bob/workspace/f", ctx)
    assert not d.allowed and "redirect target" in d.reason, d


@pytest.mark.parametrize("words, sentence", [
    ("EXIT {x..'a,b'}", _FORM_SENTENCE),
    ("{x..'a,b'} EXIT", _FORM_SENTENCE),
    ("EXIT {1..300}", _LIMIT_SENTENCE),
])
@pytest.mark.parametrize("kept", [f"{verb} {d}/a" for d in _PATH_FORMS
                                  for verb in ("rm -f", "sed -i s/a/b/", "cat")])
def test_a_trap_whose_own_words_the_check_does_not_read_is_refused(kept, words, sentence):
    # As a command with such words is.
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(f"trap {shlex.quote(kept)} {words}", ctx)
        assert not d.allowed and sentence in d.reason, (name, kept, words, d)


_SEPARATORS = {
    "&": lambda c: f"{c} & cat /workspace/notes/z.md",
    ";": lambda c: f"{c} ; cat /workspace/notes/z.md",
    "|": lambda c: f"{c} | cat",
    "&&": lambda c: f"{c} && cat /workspace/notes/z.md",
    "||": lambda c: f"{c} || cat /workspace/notes/z.md",
    "newline": lambda c: f"{c} \ncat /workspace/notes/z.md",
    ")": lambda c: f"( {c} )",
    "}": lambda c: f"{{ {c} ; }}",
}


@pytest.mark.parametrize("separator", list(_SEPARATORS))
@pytest.mark.parametrize("body, plain", [
    *((f"rm -f {{{d}/a,x}}", f"rm -f {d}/a x") for d in _PATH_FORMS),
    *((f"cat {{{d}/a,y}}", f"cat {d}/a y") for d in _PATH_FORMS),
    *((f"rm -f {d}/a", f"rm -f {d}/a") for d in _PATH_FORMS),
    *((f"cp /workspace/notes/z.md {d}/a", f"cp /workspace/notes/z.md {d}/a") for d in _PATH_FORMS),
    ("rm -rf workspace/../.claude", "rm -rf workspace/../.claude"),
])
def test_an_escaped_blank_before_a_separator_is_one_more_word(separator, body, plain):
    # Bash hands the command a word of one blank there.
    make = _SEPARATORS[separator]
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(make(body + " \\ "), ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(make(plain + " ' '"), ctx)), (name, separator, body)


@pytest.mark.parametrize("command, segments", [
    ("rm x \\ ; cat y", ["rm x ' '", "cat y"]),
    ("rm x \\ & cat y", ["rm x ' '", "cat y"]),
    ("rm x \\\t| cat", ["rm x '\t'", "cat"]),
    ("rm x \\ \ncat y", ["rm x ' '", "cat y"]),
    ("rm x \\; cat y", ["rm x \\; cat y"]),
    ("rm x \\\\ ; cat y", ["rm x \\\\", "cat y"]),
])
def test_a_segments_end_is_read_as_bash_reads_it(command, segments):
    assert _split_command_segments(command) == segments
    assert _strip_shell_structure("( rm x \\ )") == "rm x ' '"


@pytest.mark.parametrize("text, redirections", [
    ("[[ -n x ]] > f", " > f"),
    ("[[ a < b ]] >> f", " >> f"),
    ("(( (1+1) > 1 )) 2> f", " 2> f"),
    ("[[ x == ']]' ]] > f", " > f"),
    ("[[ x == \\]\\] ]] > f", " > f"),
    ("[[ -n x ]]>f", ">f"),
    ("[[ a > b ]]", ""),
    ("(( a < b ))", ""),
    ("[[ -f a", ""),
])
def test_a_tests_redirections_follow_its_end(text, redirections):
    assert redirections_of_a_test(text) == redirections


@pytest.mark.parametrize("row, plain", [
    *((f"[[ -n x ]] > {d}/a", f": > {d}/a") for d in _PATH_FORMS),
    *((f"[[ a < b ]] >> {d}/a", f": >> {d}/a") for d in _PATH_FORMS),
    *((f"(( (1+1) > 1 )) 2> {d}/a", f": 2> {d}/a") for d in _PATH_FORMS),
    *((f"[[ -n x ]] < {d}/a", f": < {d}/a") for d in _PATH_FORMS),
    *((f"if [[ -n x ]] > {d}/a; then :; fi", f": > {d}/a") for d in _PATH_FORMS),
    *((f"while (( 0 )) > {d}/a; do :; done", f": > {d}/a") for d in _PATH_FORMS),
    ("[[ a > b ]]", ":"),
    ("(( a < b ))", ":"),
])
def test_a_redirect_on_a_test_is_judged_as_any_redirect(row, plain):
    # Bash opens the file after the test's end; inside it < and > compare.
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


_KEPT = [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "sed -i s/a/b/", "cat")]


@pytest.mark.parametrize("words, callback", [
    (["-C", "rm x", "-c", "1", "arr"], "rm x"),
    (["-tC", "rm x"], "rm x"),
    (["-Crm x"], "rm x"),
    (["-c", "1", "-C", "rm x", "--", "arr"], "rm x"),
    (["-t", "arr"], None),
])
def test_mapfile_keeps_its_callback_as_bash_reads_its_words(words, callback):
    assert mapfile_callback(words) == callback


@pytest.mark.parametrize("spelling", ["mapfile -C {q} -c 1 arr", "mapfile -tC {q} -c 1 arr",
                                      "readarray -C {q} -c 1 arr", "mapfile -c 1 -C {q} -- arr"])
@pytest.mark.parametrize("kept", _KEPT)
def test_the_command_mapfile_keeps_is_checked_as_a_command(kept, spelling):
    # Bash runs it with the index and the line read after it.
    row = spelling.format(q=shlex.quote(kept)) + " < /workspace/notes/z.md"
    plain = f"{kept} 0 x < /workspace/notes/z.md"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("spelling, plain", [
    ("coproc {k}", "{k}"),
    ("coproc NAME {{ {k}; }}", "{k}"),
    ("coproc ( {k} )", "{k}"),
    ("coproc NAME ( {k} )", "{k}"),
    ("coproc NAME if true; then {k}; fi", "if true; then {k}; fi"),
    ("bash <<< {q}", "{k}"),
    ("sh <<< {q}", "{k}"),
    ("bash -s a b <<< {q}", "{k}"),
    ("bash -e -- <<< {q}", "{k}"),
    ("bash -o pipefail <<< {q}", "{k}"),
    ("bash 0<<< {q}", "{k}"),
    ("bash <<<{q}", "{k}"),
])
@pytest.mark.parametrize("kept", _KEPT)
def test_a_coprocess_and_a_here_string_fed_to_a_shell_are_checked(kept, spelling, plain):
    row = spelling.format(k=kept, q=shlex.quote(kept))
    plain = plain.format(k=kept)
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("command, commands", [
    ("bash <<< 'rm x'", ["rm x"]),
    ("bash -s a b <<< 'rm x'", ["rm x"]),
    ("bash --norc <<< 'rm x'", ["rm x"]),
    ("bash 3<<< 'rm x'", []),
    ("bash script.sh <<< 'rm x'", []),
    ("bash -x -- script.sh <<< 'rm x'", []),
    ("bash", []),
    ("bash --other <<< 'rm x'", None),
    ("bash -oe x <<< 'rm x'", None),
    ("bash 00<<< 'rm x'", ["rm x"]),
    ("<<< 'rm x' bash", ["rm x"]),
    ("bash<<<'rm x'", ["rm x"]),
    ("source /dev/stdin <<< 'rm x'", ["rm x"]),
    (". /dev/fd/0 <<< 'rm x'", ["rm x"]),
    ("source -- /dev/stdin <<< 'rm x'", ["rm x"]),
    ("source ~/.bashrc <<< 'rm x'", []),
    ("source /dev/stdin", []),
])
def test_a_shell_reads_a_here_string_as_commands_only_without_a_script(command, commands):
    assert shell_stdin_commands(command) == commands


def test_a_shell_whose_options_are_not_read_is_refused():
    d = path_shell._check_bash("bash --other <<< 'cat /workspace/notes/z.md'", _matrix()["editor"])
    assert not d.allowed and "Write the commands with bash -c instead." in d.reason, d


# Every word that hands a string to a shell or keeps one, as the check unwraps it.
_STRING_LINES = [
    "bash -c 'echo hi'", "sh -c 'echo hi'", "zsh -c 'echo hi'", "bash -lc 'echo hi'", "bash -ec 'echo hi'",
    "bash -o pipefail -c 'echo hi'", "/bin/bash -lc 'echo hi'", "/usr/bin/env bash -c 'echo hi'",
    "env bash -c 'echo hi'", "nohup bash -c 'echo hi'", "time bash -c 'echo hi'", "timeout 5 bash -c 'echo hi'",
    "xargs bash -c 'echo hi'", "command bash -c 'echo hi'", "exec bash -c 'echo hi'", "nice -n 5 bash -c 'echo hi'",
    "setsid bash -c 'echo hi'", "stdbuf -o0 bash -c 'echo hi'", "coproc bash -c 'echo hi'",
    "coproc sudo bash -c 'echo hi'", "sudo bash -c 'echo hi'", "sudo -s echo hi", "flock /tmp/l -c 'echo hi'",
    "flock /tmp/l bash -c 'echo hi'", "alias ll='ls -l'", "coproc alias ll='ls -l'", "eval 'echo hi'",
]


@pytest.mark.parametrize("operator", [">", "2>", "<", "<>"])
@pytest.mark.parametrize("target", [*(f"{d}/a" for d in _PATH_FORMS), "/proc/sys/vm/drop_caches"])
@pytest.mark.parametrize("line", _STRING_LINES)
def test_a_line_that_hands_a_shell_a_string_has_its_own_redirects_judged(line, target, operator):
    # Bash opens the file for the line itself, around the string it hands on.
    row = f"{line} {operator} {target}"
    plain = f": {operator} {target}"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("segment, words, redirections", [
    (": > '/a b'", [":"], [("", ">", "/a b")]),
    (": > '/a;b'", [":"], [("", ">", "/a;b")]),
    (":>\t/a", [":"], [("", ">", "/a")]),
    (": > $'\\x2fa'", [":"], [("", ">", "/a")]),
    (': > $"/a"', [":"], [("", ">", "/a")]),
    (": > /a\\ b", [":"], [("", ">", "/a b")]),
    ("echo a2>/d", ["echo", "a2"], [("", ">", "/d")]),
    ("echo 2 >x", ["echo", "2"], [("", ">", "x")]),
    ("echo hi>/e y", ["echo", "hi", "y"], [("", ">", "/e")]),
    (": 2>&1 >/x", [":"], [("2", ">&", "1"), ("", ">", "/x")]),
    (": {fd}<> /f", [":"], [("{fd}", "<>", "/f")]),
    (": &>> /b", [":"], [("", "&>>", "/b")]),
    (": >| /c", [":"], [("", ">|", "/c")]),
    ("cat <<- EOF x", ["cat", "x"], [("", "<<-", "EOF")]),
    ("cat <<-EOF", ["cat"], [("", "<<-", "EOF")]),
    ('cat <<""', ["cat"], [("", "<<", "")]),
    ("cat <<- ''", ["cat"], [("", "<<-", "")]),
    ("cat <<<'a b' x", ["cat", "x"], [("", "<<<", "a b")]),
    ("grep x '<' f", ["grep", "x", "<", "f"], []),
    (": >", [":"], [("", ">", None)]),
])
def test_a_segment_is_read_as_bash_reads_its_words_and_redirections(segment, words, redirections):
    # One reading: no word is both a target and an argument, and none is neither.
    reading = segment_reading(segment)
    assert [w.written for w in reading.words] == words
    assert [(r.descriptor, r.operator, r.word.written if r.word else None)
            for r in reading.redirections] == redirections


@pytest.mark.parametrize("segment, writes, reads", [
    (": <> /rw", ["/rw"], ["/rw"]),
    (": 2>&1", [], []),
    (": >&2 2>&-", [], []),
    (": >&f", ["f"], []),
    ("cat <&f", [], []),
    ("cat <<< /t", [], []),
    ("cat << /t", [], []),
    (": > {a,}", ["a"], []),
    (": > {a,b}", ["a", "b"], []),
    (": > '/open", ["/open"], []),
    ("cat < $x", [], ["$x"]),
    (": 3< /in", [], ["/in"]),
])
def test_the_operator_decides_what_a_redirection_opens(segment, writes, reads):
    assert path_shell._extract_redirect_targets(segment) == writes
    assert path_shell._extract_input_redirects(segment) == reads


_TARGETS = {
    "ansi": " $'{t}'", "ansi-hex": " $'\\x2f{r}'", "locale": ' $"{t}"', "tab": "\t{t}",
    "blank": " '/workspace/notes/x y/../../..{t}'", "semicolon": " '/workspace/notes/x;y/../../..{t}'",
    "newline": " '/workspace/notes/x\ny/../../..{t}'", "escaped-blank": " /workspace/notes/x\\ y/../../..{t}",
}


@pytest.mark.parametrize("operator", [">", ">>", "2>", "&>", "<", "<>"])
@pytest.mark.parametrize("shape", list(_TARGETS))
@pytest.mark.parametrize("d", _PATH_FORMS)
def test_a_target_answers_as_the_same_target_written_plain(d, shape, operator):
    t = f"{d}/a"
    row = f": {operator}" + _TARGETS[shape].format(t=t, r=t[1:])
    plain = f": {operator} {t}"
    for name, ctx in _matrix().items():
        d_ = path_shell._check_bash(row, ctx)
        assert _rank(d_) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d_)


@pytest.mark.parametrize("segment, words, escaped", [
    ("printf $'a\\c'", ["printf", "a\\c"], False),
    ("printf $'\\c\\'x'", ["printf", "\x1c'x"], True),
    ("printf $'a\\\\'", ["printf", "a\\"], False),
    ("printf $'\\x27'", ["printf", "'"], False),
    ("echo $'a\\'b'", ["echo", "a'b"], True),
])
def test_an_ansi_c_string_ends_where_bash_ends_it(segment, words, escaped):
    # Bash pairs each backslash with the next character; the first quote left alone closes the string.
    reading = segment_reading(segment)
    assert [w.written for w in reading.words] == words
    assert reading.escaped_quote is escaped


_ESCAPED_QUOTE_LINES = [
    "echo $'a\\'b'; {c}; echo \\'", "echo $'a\\'b' && {c} && echo \\'", "echo $'a\\'b' | {c} | echo \\'",
    "echo $'a\\'b'; {c}; echo 'c'\\''d'", "echo $'a\\'b'\n{c}\necho \\'", "[[ $'\\'' ]] && {c} && echo \\'",
]


@pytest.mark.parametrize("line", _ESCAPED_QUOTE_LINES)
@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
def test_a_command_with_an_escaped_ansi_c_quote_is_refused(command, line):
    # Bash runs the command between the two quotes; the check refuses the line with its reason.
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(line.format(c=command), ctx)
        assert not d.allowed and "holds an escaped quote" in d.reason, (name, d)


@pytest.mark.parametrize("text, arithmetic", [
    ("((x+1))", True), ("(( (1+1) > 1 ))", True), ("((x = (1 + 2) * 3))", True), ('(( "a)" == 1 ))', True),
    ("((cat x) )", False), ("((cat x); (true))", False), ("((cat x) && (true))", False), ("((cat x)", False),
    ("( (cat x) )", False),
])
def test_two_opening_parens_are_arithmetic_only_where_bash_reads_them(text, arithmetic):
    assert is_arithmetic(text) is arithmetic


@pytest.mark.parametrize("shape", ["(({c}) )", "(({c}); (true))", "(({c}) && (true))", "(({c}) | cat)",
                                   "if (({c}) ); then :; fi", "x=1; (({c}) )"])
@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
def test_a_subshell_inside_a_subshell_has_its_commands_judged(command, shape):
    row = shape.format(c=command)
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(command, ctx)), (name, row, d)


_PROTECTED_STATE = "~/.oto-dock/mcps/workspace-mcp/run.sh"


@pytest.mark.parametrize("row", [f"((echo x) > {_PROTECTED_STATE})", f"((echo x) > {_PROTECTED_STATE} )",
                                 f"[[ a > {_PROTECTED_STATE} ]]", f"(( 1 > {_PROTECTED_STATE} ))"])
def test_the_floor_meets_every_target_of_a_test_or_two_parens(row):
    # The admin agent's pass judges the whole segment's targets, a test's comparisons included.
    for name in ("admin-agent", "remote-full-admin-agent"):
        ctx = _matrix()[name]
        plain = path_shell._check_bash(f"echo x > {_PROTECTED_STATE}", ctx)
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(plain), (name, row, d)


@pytest.mark.parametrize("segment, moved", [
    (">/dev/null rm -f x", "rm -f x >/dev/null"),
    ("2>/dev/null A=1 rm x", "A=1 rm x 2>/dev/null"),
    ("< in cat", "cat < in"),
    (" 2>&1 >f  cmd", "cmd 2>&1 >f"),
    ("<<< 'rm x' bash", "bash <<< 'rm x'"),
    ("> f echo hi # note", "echo hi > f # note"),
    ("cat x > f", None),
    ("> f", None),
])
def test_redirections_before_a_name_are_read_after_its_words(segment, moved):
    assert redirections_last(segment) == moved


@pytest.mark.parametrize("segment, name", [
    ("2>/dev/null rm x", "rm"), ("bash<<<'rm x'", "bash"), ("A=1 > f /usr/bin/cat x", "cat"), ("$'rm' x", "rm"),
])
def test_a_commands_name_is_its_first_word_as_bash_reads_it(segment, name):
    assert _extract_command_name(segment) == name


@pytest.mark.parametrize("lead", [">/dev/null", "2>/dev/null", "< /dev/null", "> /dev/null 2>&1"])
@pytest.mark.parametrize("wrapper", ["", "env ", "sudo ", "timeout 5 ", "coproc ", "A=1 "])
@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
def test_a_redirect_before_a_commands_name_answers_as_written_last(command, wrapper, lead):
    row, plain = f"{wrapper}{lead} {command}", f"{wrapper}{command} {lead}"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("lead", [">/dev/null", "2>/dev/null"])
@pytest.mark.parametrize("shape", ["{lead} env {c}", "{lead} bash -c {q}", "{lead} eval {q}", "{lead} sudo {c}",
                                   "{lead} timeout 5 {c}"])
@pytest.mark.parametrize("command", [f"rm -f {d}/a" for d in _PATH_FORMS])
def test_a_redirect_before_a_wrapper_answers_as_written_last(command, shape, lead):
    row = shape.format(lead=lead, c=command, q=shlex.quote(command))
    plain = shape.format(lead="", c=command, q=shlex.quote(command)).strip() + f" {lead}"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("spelling", ["<<< {q} bash", "bash<<<{q}", "sh<<< {q}", "bash 00<<< {q}",
                                      "source /dev/stdin <<< {q}", ". /dev/stdin <<< {q}", "<<< {q} source /dev/fd/0"])
@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
def test_a_here_string_fed_to_a_shell_is_read_in_every_spelling_bash_runs(command, spelling):
    row, plain = spelling.format(q=shlex.quote(command)), f"bash -c {shlex.quote(command)}"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("spelling", ["mapfile -C {q} -c 1 arr", "readarray -C {q} -c 1 arr"])
@pytest.mark.parametrize("kept", ["echo loaded", "printf .", "cp /workspace/notes/z.md", "mv /workspace/notes/z.md",
                                  "tee", *(f"rm -f {d}/a" for d in _PATH_FORMS)])
def test_a_callback_answers_as_it_does_with_a_name_in_the_lines_place(kept, spelling):
    # Bash hands the callback the index and the line read; the line is judged as the name it is.
    row = spelling.format(q=shlex.quote(kept)) + " < /workspace/notes/z.md"
    plain = f"{kept} 0 x < /workspace/notes/z.md"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) == _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


@pytest.mark.parametrize("line", ["> {t} echo hi", ">> {t} echo hi", "2> {t} ls", "&> {t} echo hi", "< {t} cat",
                                  "A=1 > {t} echo hi", "env > {t} echo hi", "sudo > {t} echo hi", "coproc > {t} echo hi",
                                  "> {t} bash -c 'echo hi'", "echo a; > {t} echo hi"])
@pytest.mark.parametrize("comment", [" # note", " #note"])
@pytest.mark.parametrize("d", _PATH_FORMS)
def test_a_redirect_before_a_name_answers_the_same_before_a_comment(d, comment, line):
    row = line.format(t=f"{d}/a")
    for name, ctx in _matrix().items():
        d_ = path_shell._check_bash(row + comment, ctx)
        assert _rank(d_) == _rank(path_shell._check_bash(row, ctx)), (name, row, d_)


@pytest.mark.parametrize("line,seconds", [
    ("(( " + "a & " * 16000 + "a ))", 4), ("(( " + "a || " * 12000 + "a ))", 3)])
def test_a_line_of_opening_parens_is_read_in_one_pass(line, seconds):
    # Each bound is at least twice the row's own cost on the reference machine, the last twice a first
    # read of its line in a fresh process (1.5 seconds).
    started = thread_cpu()
    path_shell._check_bash(line, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(seconds), len(line)


@pytest.mark.parametrize("text, peeled", [
    ("cat x)))", "cat x"), ("cat x ) ) )", "cat x"), ("then))", ""), ("a))", "a"), (")))", ""),
    ("cat 'x)'))", "cat 'x)'"), ("cat x\\)))", "cat x\\)"), ("cat x\\\\))", "cat x\\\\"),
    ("cat x\\ ))", "cat x' '"), ("cat x\\  ) )", "cat x' '"), ('cat "x))"', 'cat "x))"'),
    ("if (( n > 3 ))", "(( n > 3 ))"),
])
def test_the_closing_parens_come_off_as_one_at_a_time(text, peeled):
    assert _strip_shell_structure(text) == peeled


@pytest.mark.parametrize("text, peeled", [
    ("(cat a) 2>&1", "cat a 2>&1"), ("cat a)) >f", "cat a >f"), ("cat a) >f) >g", "cat a >f >g"),
    ("cat a ) </dev/null", "cat a </dev/null"), ("(cat a)2>&1", "cat a 2>&1"), ("(bash) <<< 'cmd'", "bash <<< 'cmd'"),
    ("cat a\\ ) 2>&1", "cat 'a ' 2>&1"), ("( (cat a) ) &>/dev/null", "cat a &>/dev/null"),
    # Not a subshell's paren, or not redirections alone after it: as before.
    ("echo $(date) > f", "echo $(date) > f"), ("diff <(ls a) <(ls b) > f", "diff <(ls a) <(ls b) > f"),
    ("cat 'a)' 2>&1", "cat 'a)' 2>&1"), ("cat a\\) 2>&1", "cat a\\) 2>&1"), ("cat a) b", "cat a) b"),
    ("a) cmd >f", "cmd >f"), ("case $x in a) >f", ">f"), ("cat a) >f b", "cat a) >f b"),
])
def test_a_subshells_closing_parens_come_off_before_its_redirections(text, peeled):
    assert shlex.split(_strip_shell_structure(text)) == shlex.split(peeled)


@pytest.mark.parametrize("count", [2000, 5000])
def test_closing_parens_each_with_a_redirection_are_read_in_one_pass(count):
    started = thread_cpu()
    path_shell._check_bash("echo x" + ") >f" * count, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(1), count


@pytest.mark.parametrize("count", [2000, 5000])
def test_labels_each_with_a_redirection_are_read_in_one_pass(count):
    # Each bound is about twice the row's cost on the reference machine (0.49 and 0.97
    # seconds).
    started = thread_cpu()
    path_shell._check_bash("a) 2>&1 " * count, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(2), count


@pytest.mark.parametrize("blank", ["\x0b", "\x0c", "\u00a0", "\u2003", "\n"])
@pytest.mark.parametrize("command", ["rm -f /knowledge/notes/a", "cat /users/bob/workspace/a",
                                     "sudo cat /users/bob/workspace/a", "cat /workspace/notes/z.md"])
def test_an_opening_paren_and_any_whitespace_after_it_come_off_together(command, blank):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(f"({blank}{command}", ctx)
        assert _answer(d) == _answer(path_shell._check_bash(f"( {command}", ctx)), (name, d)


@pytest.mark.parametrize("line", [
    "if (( n > 3 )); then echo big; fi", "if (( n == 3 )); then :; fi", "while (( i < 3 )); do (( i++ )); done",
    "until (( i > 3 )); do (( i++ )); done", "if true; then :; elif (( n > 3 )); then :; fi", "! (( n > 3 ))",
    "{ (( n > 3 )); }", "if true; then (( n++ )); fi", "f() { (( n > 3 )); }", "for i in 1 2 3; do (( sum += i )); done",
    "(( n > 3 )) || exit 1",
])
def test_an_arithmetic_test_after_a_keyword_answers_as_alone(line):
    # Read, with no target judged inside it.
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(line, ctx)
        assert _answer(d) == _answer(path_shell._check_bash(":", ctx)), (name, line, d)


@pytest.mark.parametrize("line", ["(( a > (b + 1) ))", "if (( x < (y + 1) )); then echo; fi",
                                  "(( i > (n - 1) )) && break", "(( (a) > (b) ))", "(( a >> (b) ))"])
def test_an_arithmetic_comparison_is_no_redirection(line):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(line, ctx)
        assert _answer(d) == _answer(path_shell._check_bash(":", ctx)), (name, line, d)


@pytest.mark.parametrize("line", ["(( n > )); echo ran", "echo $(( 1 > (0 + 1) ))"])
def test_bash_runs_these_comparisons_so_no_redirection_refusal_comes(line):
    # The first fails its arithmetic when it runs; the second is an arithmetic expansion.
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(line, ctx)
        assert "has no file after it" not in (d.reason or ""), (name, line, d)


@pytest.mark.parametrize("line", ["echo hi >", "echo hi > ; ls", "cat <"])
def test_a_redirection_with_no_word_is_still_refused(line):
    d = path_shell._check_bash(line, _matrix()["editor"])
    assert not d.allowed and "has no file after it" in d.reason, d


@pytest.mark.parametrize("shape", ["((echo ok & {c}) )", "if ((echo ok & {c}) ); then :; fi",
                                   "((echo ok & {c}) ) | cat"])
@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
def test_a_lone_ampersand_ends_a_command_inside_two_parens_that_are_no_arithmetic(command, shape):
    row, plain = shape.format(c=command), f"(echo ok & {command})"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(plain, ctx)), (name, row, d)


def test_a_separator_ends_a_command_whatever_parens_stand_around_it():
    assert _split_command_segments("(( a & b )) && cat x") == ["(( a", "b ))", "cat x"]
    assert _split_command_segments("(( a || b | c |& d && e ))") == ["(( a", "b", "c", "d", "e ))"]
    # Inside an unquoted ${ } a lone & is a letter of the word, as bash reads it.
    assert _split_command_segments("echo ${x:-a & b} & ls") == ["echo ${x:-a & b}", "ls"]


@pytest.mark.parametrize("expansion", ["${x:-$'a\\'b'}", "${x:+$'a\\'b'}", "${x/q/$'a\\'b'}"])
@pytest.mark.parametrize("command", [f"rm -f {d}/a" for d in _PATH_FORMS])
def test_an_escaped_ansi_c_quote_inside_an_expansion_is_refused(command, expansion):
    row = f"echo {expansion} ; {command} ; echo {expansion} \\'"
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert not d.allowed and "holds an escaped quote" in d.reason, (name, d)


def test_the_escaped_quote_refusal_comes_before_an_uneven_quote():
    d = path_shell._check_bash("echo $'it\\'s'", _matrix()["editor"])
    assert not d.allowed and "holds an escaped quote" in d.reason, d


@pytest.mark.parametrize("target", ["(Join-Path $HOME 'x.txt')", "$(Join-Path $HOME 'x.txt')", "@('x.txt')",
                                    "('a' + '.txt')"])
def test_a_powershell_redirect_to_an_expression_asks_at_least(target):
    # PowerShell writes the file the expression names when the line runs.
    for name, ctx in _matrix().items():
        if "admin-agent" in name:
            continue  # the admin agent's pass answers with its floor alone
        d = path_shell._check_powershell(f"echo hi > {target}", ctx)
        plain = path_shell._check_powershell("echo hi > x.txt", ctx)
        assert _rank(d) >= 4 or d.permission_tier == plain.permission_tier == "admin", (name, d)


@pytest.mark.parametrize("shape", ["(( x <<= 2 ))\n{c}", "(( x = 1 << n ))\n{c}", "(( flags |= 1 << bit ))\n{c}"])
@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
def test_a_shift_inside_arithmetic_is_no_heredoc(command, shape):
    row = shape.format(c=command)
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(command, ctx)), (name, row, d)


@pytest.mark.parametrize("shape", ["<< EOF bash\n{c}\nEOF", "<< 'EOF' sh\n{c}\nEOF",
                                   "source /dev/stdin << EOF\n{c}\nEOF", ". /dev/stdin << EOF\n{c}\nEOF"])
@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
def test_a_heredoc_fed_to_a_shell_or_source_is_read_as_commands(command, shape):
    row = shape.format(c=command)
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert _rank(d) >= _rank(path_shell._check_bash(command, ctx)), (name, row, d)


@pytest.mark.parametrize("command", [": >", "echo hi >", "cat <<", "env <cmd> <args>", "echo hi 2>&1 >",
                                     "/bin/bash -lc 'echo hi >'"])
def test_a_redirection_with_no_file_after_it_is_refused(command):
    # Bash refuses the whole line.
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(command, ctx)
        assert not d.allowed and "has no file after it" in d.reason, (name, d)


def test_an_empty_quoted_target_is_a_word():
    d = path_shell._check_bash(': > ""', _matrix()["editor"])
    assert "has no file after it" not in (d.reason or ""), d


@pytest.mark.parametrize("segment, targets", [
    ("Get-Process > /users/bob/workspace/out.txt", ["/users/bob/workspace/out.txt"]),
    ("gps > 'C:\\a b.txt'", ["C:\\a b.txt"]),
    ("gps *> \"C:\\x y\"", ["C:\\x y"]),
    ("gps 2>&1 > x.txt", ["x.txt"]),
    ("gps >> a` b", ["a b"]),
    ("gps > 'it''s'", ["it's"]),
    ("echo a\\>b", ["b"]),
])
def test_powershell_reads_a_redirects_word_as_powershell_does(segment, targets):
    assert _ps_redirect_targets(segment) == targets


# The functions of the command check that hold a redirection's operator, each
# with what it reads. A target is read by ``segment_reading`` alone.
_OPERATOR_READERS = {
    ("path_shell_words", "_shell_items"): "the operator characters between words",
    ("path_shell_words", "_read_segment"): "the one reader of a segment's redirections",
    ("path_shell_words", "_read_redirection"): "the one reader of a segment's redirections",
    ("path_shell_words", "file"): "the one reader: what a redirection opens",
    ("path_shell_words", "redirections_last"): "the one reader: redirections before a command's name",
    ("path_shell_words", "writes"): "the one reader: what a redirection opens",
    ("path_shell_words", "_awk_print_targets"): "an awk program's own output operators",
    ("path_shell_words", "root_delete_by_words"): "a root delete's words, its redirections left out",
    ("path_shell_words", "_after_a_heredoc_operator"): "a default's view leaves a heredoc's word out",
    ("path_shell_words", "_after_a_redirection"): "a default's view: a redirection's word is no command word",
    ("path_shell_segments", "_split_command_segments"): "where a segment ends",
    ("path_shell_segments", "_split_background_writes"): "where a segment ends, as sh reads `&>`",
    ("path_shell_segments", "_shell_freed_of_its_paren"): "a subshell's own input, after the shell named in it",
    ("path_shell_segments", "_subshell_parens"): "a subshell's parens, never a process substitution's",
    ("path_shell_segments", "_ends_in_the_background"): "where a segment ends",
    ("path_shell_segments", "_ends_with_escape"): "where a segment ends",
    ("path_shell_segments", "_heredoc_operator"): "a heredoc's body, before segments exist",
    ("path_shell_segments", "shell_stdin_commands"): "a here-string, from the one reader",
    ("path_shell_subst", "lift_substitutions"): "a process substitution",
    ("path_shell_subst", "_subst_end"): "a process substitution",
    ("path_shell_subst", "_expansion_end"): "a process substitution inside an expansion",
    ("path_shell_remote", "_commands"): "the words ssh sends, its redirections left out and not judged",
    ("path_shell_remote", "_read_word"): "the words ssh sends, its redirections left out and not judged",
    ("path_shell_remote", "_redirection_end"): "the words ssh sends, its redirections left out and not judged",
    ("path_shell_powershell", "_ps_redirect_targets"): "PowerShell's own redirections",
    ("path_shell_powershell", "_ps_ends_a_pipeline"): "PowerShell's lone ampersand: a stream's merge stays whole",
    ("path_shell_paths", "unread_paths"): "the guard for a segment the one reader does not read",
    ("path_shell_words", "holds_unread_redirection"): "the guard for a segment the one reader does not read",
}


def test_one_reader_reads_a_redirections_target():
    import ast
    from pathlib import Path
    operator = re.compile(r"[<>&|(\-0-9]*[<>][<>&|(\-0-9]*")
    found = set()
    for path in sorted((Path(path_shell.__file__).parent).glob("path_shell*.py")):
        for fn in ast.walk(ast.parse(path.read_text())):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                    isinstance(node, ast.Constant) and isinstance(node.value, str) and operator.fullmatch(node.value)
                    for node in ast.walk(fn)):
                found.add((path.stem, fn.name))
    assert found == set(_OPERATOR_READERS), sorted(found ^ set(_OPERATOR_READERS))


@pytest.mark.parametrize("line, string", [
    ("bash -c 'rm x' > f", "rm x"),
    ("bash -c >/dev/null 'rm x'", "rm x"),
    ("bash -c 2> f 'rm x'", "rm x"),
    ("bash > f -c 'rm x'", "rm x"),
    ("bash -e > f -c 'rm x' a b", "rm x"),
    ("bash -c $'rm x' > f", "rm x"),
])
def test_a_shell_finds_its_string_among_the_words_without_redirections(line, string):
    unwrapped = _unwrap_segment(line)
    assert (unwrapped.kind, unwrapped.inner) == ("string", string)


@pytest.mark.parametrize("d", _PATH_FORMS)
@pytest.mark.parametrize("line", ["bash -c >/dev/null {q}", "bash -c 2>/dev/null {q}", "bash >/dev/null -c {q}",
                                  "timeout 5 bash -c 2>/dev/null {q}"])
def test_the_string_after_a_redirect_on_a_shells_line_is_checked(line, d):
    row = line.format(q=shlex.quote(f"rm -f {d}/a"))
    for name, ctx in _matrix().items():
        d_ = path_shell._check_bash(row, ctx)
        assert _rank(d_) >= _rank(path_shell._check_bash(f"rm -f {d}/a", ctx)), (name, row, d_)


@pytest.mark.parametrize("cmd, direct", [
    ("find /proc/sys/vm -name drop_caches -exec tee {} \\;", "tee /proc/sys/vm/drop_caches"),
    ("find /proc/sys/vm -name drop_caches -exec sed -i 's/0/1/' {} \\;", "sed -i 's/0/1/' /proc/sys/vm/drop_caches"),
    ("find /sys/class/leds -name brightness -exec tee {} \\;", "tee /sys/class/leds/brightness"),
    ("find /proc/sys/vm -name drop_caches -delete", "rm /proc/sys/vm/drop_caches"),
])
def test_the_floor_meets_finds_folders_in_every_pass(cmd, direct):
    # Wherever the direct write is refused or marked destructive, so is the
    # find, in every place.
    for name, ctx in _matrix().items():
        f, p = path_shell._check_bash(cmd, ctx), path_shell._check_bash(direct, ctx)
        assert not f.allowed or (p.allowed and (f.destructive or not p.destructive)), (name, f, p)


@pytest.mark.parametrize("option", ["-L", "-H", "-P", "-D tree", "-O3", "-L -O3"])
def test_finds_folder_is_read_past_its_own_leading_options(option):
    # In every place the folder is judged as without the option, for a read
    # and for an edit in place.
    from auth.path_shell_paths import _extract_path_args
    assert _extract_path_args("find", f"find {option} /a /b -name x") == (["/a", "/b"], [])
    for plain in ("find /users/bob/workspace -name '*.md'", "find /etc -name passwd",
                  "find /users/bob/workspace -name '*.md' -exec cat {} \\;",
                  "find /workspace/notes -name '*.md' -exec sed -i 's/a/b/' {} \\;",
                  "find /knowledge/notes -name '*.tmp' -delete"):
        with_option = plain.replace("find ", f"find {option} ", 1)
        for name, ctx in _matrix().items():
            assert _answer(path_shell._check_bash(with_option, ctx)) == _answer(path_shell._check_bash(plain, ctx)), \
                (name, with_option)


def _find_placed(place: str, folder: str, rest: str) -> tuple[str, str]:
    """The find that names ``folder`` in ``place``, and its plain form."""
    first, tail = rest.split(" ", 2)[:2], rest.split(" ", 2)[2:]
    test, after = " ".join(first), " ".join(tail)
    if place == "after a test":
        return f"find {test} {folder} {after}".rstrip(), f"find {folder} {rest}"
    if place == "a second folder after a test":
        return f"find /workspace/notes {test} {folder} {after}".rstrip(), f"find /workspace/notes {folder} {rest}"
    if place == "a bracket":
        return f"find {folder} \\( {test} \\) {after}".rstrip(), f"find {folder} {rest}"
    if place == "a !":
        return f"find {folder} ! {test} {after}".rstrip(), f"find {folder} {rest}"
    return f"find {place} {folder} {rest}", f"find {folder} {rest}"


@pytest.mark.parametrize("place", [
    "after a test", "a second folder after a test", "--", "-E", "-X", "-d", "-s", "-x", "-S dfs", "-j2",
    "-f", "-L -O3 --", "a bracket", "a !",
])
def test_every_folder_find_searches_is_judged_wherever_it_stands(place):
    # In every place the find answers as its plain form, for a read, a read
    # through -exec cat, an edit in place and a -delete.
    for folder, rest in (("/users/bob/workspace", "-name '*.md'"), ("/etc", "-name passwd"),
                         ("/users/bob/workspace", "-name '*.md' -exec cat {} \\;"),
                         ("/knowledge/notes", "-name '*.md' -exec sed -i 's/a/b/' {} \\;"),
                         ("/knowledge/notes", "-name '*.tmp' -delete")):
        row, plain = _find_placed(place, folder, rest)
        for name, ctx in _matrix().items():
            assert _answer(path_shell._check_bash(row, ctx)) == _answer(path_shell._check_bash(plain, ctx)), \
                (name, row)


def test_finds_folders_are_told_from_its_tests_values():
    from auth.path_shell_paths import _extract_path_args
    for segment, folders in (
            ("find -name x /a -type f /b", ["/a", "/b"]),
            ("find /a -newer /b/ref -name x", ["/a"]),
            ("find /a -newermt 2026-01-01 -fprintf /c/out '%p' -name x", ["/a"]),
            ("find /a -exec cat {} \\; /b", ["/a", "/b"]),
            ("find /a -depth 2 -exit 3 -o -print /b", ["/a", "/b"]),
            ("find -f /a -L -O2 -j4 -- /b", ["/a", "/b"]),
            ("find /a \\( -name x -o -name y \\) , ! -name z", ["/a"])):
        assert _extract_path_args("find", segment) == (folders, []), segment
    # After a word the table does not know, the next word is a folder, and so
    # is the start folder.
    assert _extract_path_args("find", "find -word /a -name x") == (["/a", "."], [])


def test_the_floor_reads_the_folders_find_writes():
    for cmd in ("find /proc/sys/vm -name drop_caches -exec tee {} \\;",
                "find /proc/sys/vm -name drop_caches -exec env tee {} \\;"):
        d = path_shell._check_bash(cmd, _matrix()["admin-agent"])
        assert not d.allowed and "Write to /proc blocked" in d.reason, (cmd, d)
    d = path_shell._check_bash("find /proc/sys/vm -name drop_caches -exec cat {} \\;", _matrix()["admin-agent"])
    assert d.allowed, d


def test_a_flag_that_takes_a_value_keeps_its_letter():
    from auth.path_shell_paths import _extract_path_args
    assert _extract_path_args("sort", "sort -ko /workspace/a.txt") == (["/workspace/a.txt"], [])
    assert _extract_path_args("sort", "sort -t, -k2 /workspace/a.txt") == (["/workspace/a.txt"], [])
    assert _extract_path_args("dd", "dd if=/workspace/a of=/workspace/b bs=1") == (["/workspace/a"], ["/workspace/b"])


# --- a comment ends at its line's end ------------------------------------------

def _at_least(check, row, plain):
    """``row`` answers as its plain form or above it, in every place."""
    for name, ctx in _matrix().items():
        d = check(row, ctx)
        assert _rank(d) >= _rank(check(plain, ctx)), (name, row, d)


def _as_codex(line):
    return "/bin/bash -lc " + shlex.quote(line)


_LINE_COMMANDS = ["rm -f /users/bob/workspace/a", "cat /knowledge/notes/a",
                  "rm -rf " + _CLAUDE_DIR.replace("/workspace", "workspace/..", 1), "rm -f {/users/bob/workspace/a,x}"]


@pytest.mark.parametrize("form", [str, _as_codex], ids=["plain", "codex"])
@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("line", ["echo hi # it's\nCMD # it's", ": # don't\nCMD\n: # don't",
                                  'echo a # "x\nCMD\necho b # "y', "echo hi # it's\nCMD\necho ho # it's",
                                  "echo hi #'\nCMD\necho ho #'"])
def test_a_command_on_the_line_after_a_comment_is_judged(line, command, form):
    _at_least(path_shell._check_bash, form(line.replace("CMD", command)), form(f"echo x\n{command}\necho y"))


@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
@pytest.mark.parametrize("line", [
    "# don't\nCMD\n# don't", "echo hi\t# it's\nCMD\n: # it's", "echo a;# it's\nCMD\n: # it's",
    "echo a &# it's\nCMD\n: # it's", "true &&# it's\nCMD\n: # it's", "echo a |# it's\nCMD\n: # it's",
    "(# it's\nCMD\n) # it's", "a=(# it's\n)\nCMD\n: # it's", "(echo a)# it's\nCMD\n: # it's",
    "echo a\\\\ # it's\nCMD\n: # it's", "echo a \\\n# it's\nCMD\n: # it's", "echo a # it's \\\nCMD\n: # it's",
    "echo a # it's <<X\nCMD\nX\n: # it's", "echo a # it's \"\nCMD\n: # \"it's", "# 1'\n# 2\"\nCMD\n# 3\"\n# 4'",
    "echo ${x%% *} # it's\nCMD\n: # it's", "cat <<X # it's\nb\nX\nCMD\n: # it's", "sudo ALONE # it's\n: # it's",
    "echo $(echo a # it's\nCMD\n: # it's\n)", "{ # it's\nCMD\n} # it's", "if true; then # it's\nCMD\nfi # it's",
    "f() { # it's\nCMD\n} # it's\nf", "eval \"echo a # it's\nCMD\n: # it's\"", ": # it's\nbash -c 'ALONE' # it's",
    "[[ $x =~ (#|a) ]] || echo a # it's\nCMD\n: # it's", "echo a # it's\nCMD\necho 'b",
])
def test_the_commands_around_a_comment_are_judged_wherever_the_shell_reads_one(line, command):
    row = line.replace("CMD", f"ls\n{command}").replace("ALONE", command)
    _at_least(path_shell._check_bash, row, f"echo x\n{command}\necho y")


@pytest.mark.parametrize("command", [f"{verb} {d}/a" for d in _PATH_FORMS for verb in ("rm -f", "cat")])
@pytest.mark.parametrize("line", [
    "echo a\\ #'b' ; CMD", "echo ${x:- #'b'} ; CMD", "echo ${x:-${y} #'b'} ; CMD", "a[ #'x']=1 ; CMD",
    "[[ x =~ a( #'b') ]] ; CMD", "[[ x == @(a;b #'c') ]] ; CMD", "(( 1 # '2' )) ; CMD", "echo a\\\n#'b' ; CMD",
    "echo a\r#'b' ; CMD", "zsh -ic \"echo hi # 'b' ; CMD\"",
])
def test_a_command_on_a_line_whose_hash_opens_no_comment_is_judged(line, command):
    # The shell runs the command: whatever the check takes for a comment, the line is read with it too.
    _at_least(path_shell._check_bash, line.replace("CMD", command), f"echo x ; {command}")


def test_every_comment_is_left_out_of_its_segment_in_the_first_reading():
    left_out: list[str] = []
    assert _split_command_segments("ls a # it's\ncat b # it's", left_out) == ["ls a", "cat b"]
    assert left_out == ["# it's", "# it's"]
    left_out = []
    assert _split_command_segments("ls # a; cat b", left_out) == ["ls"] and left_out == ["# a; cat b"]
    # The reading that leaves none out, and words that hold a #.
    assert _split_command_segments("ls # a; cat b") == ["ls # a", "cat b"]
    for command in ("echo a\\ #'b'", "echo a#'b'", "echo ${x%% #*}'b'"):
        left_out = []
        read = _split_command_segments(command)
        assert _split_command_segments(command, left_out) == read and left_out == []


def test_a_quote_left_open_after_a_comment_refuses_nothing_by_itself():
    # A hash sign taken for a comment by mistake may leave a quote open: the line is read with it too.
    assert _split_command_segments("ls # it's\necho 'b", []) == ["ls"]
    with pytest.raises(ValueError):
        _split_command_segments("ls\necho 'b", [])


@pytest.mark.parametrize("line, plain", [
    ('v=${l%% #*}; echo "\ntext\n"', 'v=${l}; echo "\ntext\n"'),
    ("[[ $l =~ (#|$) ]] || echo '\ntext\n'", "[[ $l =~ (b|$) ]] || echo '\ntext\n'"),
    ("[[ $l =~ ^[[:space:]]*(#|$) ]] || echo '\ntext\n'", "[[ $l =~ ^[[:space:]]*(b|$) ]] || echo '\ntext\n'"),
    ("git commit -m \"$(cat <<'EOF'\nFix\n1) close \"fixes #12\" links\nEOF\n)\"",
     "git commit -m \"$(cat <<'EOF'\nFix\n1) close \"fixes 12\" links\nEOF\n)\""),
    ('for f in *.py; do\n  # don\'t touch "x"\n  echo "$f"  # it\'s fine\ndone', 'for f in *.py; do\n  echo "$f"\ndone'),
    ("cat <<'EOF'\n# it's\n# it's\nEOF\nls workspace # 'x'", "cat <<'EOF'\nb\nEOF\nls workspace"),
    ("ls workspace # 'x' and \"y\"", "ls workspace"), ("echo \"# it's\" '# \"x'", "echo a b"),
])
def test_an_everyday_line_with_a_quote_after_a_hash_answers_as_one_without(line, plain):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(line, ctx)
        assert _rank(d) == _rank(path_shell._check_bash(plain, ctx)), (name, line, d)


@pytest.mark.parametrize("line", ["#'\n" * 21000, "# " * 32000, "echo a # it's\n" * 4500, " #'" * 21000,
                                  "${x:- #'} " * 6500, "\"\n\"${ #' '" * 7000],
                         ids=["short lines", "no quote", "lines", "one line", "expansions", "one segment"])
def test_a_line_of_comments_is_read_in_one_pass(line):
    started = thread_cpu()
    path_shell._check_bash(line, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(2), len(line)


def test_the_comments_of_one_line_are_looked_for_once():
    started = thread_cpu()
    _split_command_segments("# " * 100000, [])
    assert thread_cpu() - started < cpu_bound(1)


@pytest.mark.parametrize("form", [str, _as_codex], ids=["plain", "codex"])
@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("line", ["echo a\\ #b ; CMD", "echo a\\ # b ; CMD", "echo a\\\t#b ; CMD",
                                  "echo a\\\\\\ #b ; CMD", "echo x\\ #y | CMD", "echo \\;#x ; CMD", "echo \\&#x ; CMD",
                                  "echo \\|#x && CMD", "echo \\(#x\\) ; CMD",
                                  "find workspace -name x -exec echo {} \\;#x ; CMD"])
def test_a_command_after_a_word_that_holds_a_hash_is_judged(line, command, form):
    _at_least(path_shell._check_bash, form(line.replace("CMD", command)), form(f"echo x ; {command}"))


# --- a path as PowerShell reads it ---------------------------------------------

_FRANK, _SECRET = "C:\\Users\\frank\\", "C:\\Users\\bob\\secret.txt"
_STEPS = f"{_FRANK}a\\..\\..\\bob\\secret.txt"
_STEPS_ESCAPED = _FRANK + "a\\..\\..\\bob\\secret.txt".replace("\\", "`u{5c}")


@pytest.mark.parametrize("row, plain", [
    *((form.format(_STEPS_ESCAPED), form.format(_STEPS)) for form in (
        "echo hi > {}", 'echo hi > "{}"', "Set-Content -Path {}", "Out-File {}", "Get-Content {}", "Remove-Item {}")),
    (f"echo hi > `\n{_SECRET}", f"echo hi > {_SECRET}"),
    (f"Get-Content `\n  {_SECRET}", f"Get-Content {_SECRET}"),
])
def test_a_powershell_path_answers_as_its_plain_form(row, plain):
    _at_least(path_shell._check_powershell, row, plain)


_PLAIN = "/users/bob/workspace/a"
_CODED = "/users/b`u{6f}b`u{2F}workspace/`u{000061}"


@pytest.mark.parametrize("row, plain", [
    *((form.format(_CODED), form.format(_PLAIN)) for form in (
        "Get-Content {}", "Get-Content -Path \"{}\"", "echo hi >{}", "echo hi; Remove-Item -Path {}", "cat {} | echo",
        "powershell.exe -Command 'Get-Content {}'", "pwsh -c \"Get-Content {}\"", "cmd /c \"type {}\"")),
    *((f"Get-Content {gap}{_PLAIN}", f"Get-Content {_PLAIN}") for gap in (
        "`\r\n  ", "`\r", "`\n`\n", "` ", "`\t ", "` `\n ")),
    (f"echo hi >`\n{_PLAIN}", f"echo hi >{_PLAIN}"), (f"echo hi >` {_PLAIN}", f"echo hi >{_PLAIN}"),
    (f"Get-Con`u{{74}}ent {_PLAIN}", f"Get-Content {_PLAIN}"), (f"echo a;`\nGet-Content {_PLAIN}", f"Get-Content {_PLAIN}"),
    (f"Copy-Item 'workspace/a'`\n-Destination {_PLAIN}", f"Copy-Item 'workspace/a' -Destination {_PLAIN}"),
    (f"Copy-Item (a)`\n-Destination {_PLAIN}", f"Copy-Item (a) -Destination {_PLAIN}"),
    ("powershell -EncodedCommand " + base64.b64encode(f"Get-Content {_CODED}".encode("utf-16-le")).decode(),
     "powershell -EncodedCommand " + base64.b64encode(f"Get-Content {_PLAIN}".encode("utf-16-le")).decode()),
    # Windows PowerShell 5.1 knows no such escape: what it opens is judged too.
    ("Get-Content C:\\Users\\bob\\..\\frank`u{5c}a", "Get-Content C:\\Users\\franku{5c}a"),
])
def test_a_powershell_word_is_judged_in_every_spelling(row, plain):
    _at_least(path_shell._check_powershell, row, plain)


@pytest.mark.parametrize("text, read", [
    ("a`u{5c}b", "a`\\b"), ('"a`u{5c}b"', '"a`\\b"'), ("'a`u{5c}b'", "'a`u{5c}b'"), ("a`u{20}b", "a`" + " b"),
    ('a`u{22}b "c`u{22}d"', 'a`"b "c`"d"'), ("a`u{1F600}", "a`\U0001f600"), ("a``u{5c}b", "a``u{5c}b"),
    ("a`u{60}u{5c}b", "a``u{5c}b"), ("a`U{5c}b", "a`U{5c}b"),
    # No character of a path: as written.
    ("a`u{0}b", "a`u{0}b"), ("a`u{d800}b", "a`u{d800}b"), ("a`u{110000}b", "a`u{110000}b"), ("a`u{}b", "a`u{}b"),
    ("a`u{0000041}b", "a`u{0000041}b"), ("a`u5cb", "a`u5cb"),
    ("a `\n b", "a   b"), ("a `\r\n b", "a   b"), ("` a", " a"), ("a >` b", "a > b"), ("a,`\nb", "a, b"), ("(a)`\nb", "(a) b"),
    ("a`u{00005c}b", "a`\\b"),
    # Inside a word a blank or a line break is one of its letters.
    ("a` b", "a` b"), ("a`\nb", "a`\nb"), ("a'b'` c", "a'b'` c"), ("C:\\Users\\First` Last\\a", "C:\\Users\\First` Last\\a"),
    ("a`u{62}` c", "a`b` c"), ("'a'`\n'b'", "'a' 'b'"), ('"a `\nb"', '"a `\nb"'), ("'a `\nb'", "'a `\nb'"),
    ("a\u00a0`\n b", "a\u00a0  b"), ("a\u3000` c", "a\u3000 c"),
    ("a `b` c", "a `b` c"), ("a`", "a`"), ("a 'b`' `\nc", "a 'b`'  c"),
])
def test_powershell_7s_escapes_are_read_as_it_reads_them(text, read):
    assert _ps_escapes_read(text) == read


@pytest.mark.parametrize("line", ["Get-Content a" + "`u{5c}b" * 9000, "`\n " * 21000, "a` " * 21000, "`" * 64000,
                                  "`u{" * 21000, "'`" * 32000], ids=["codes", "lines", "blanks", "one letter", "open", "quotes"])
def test_a_powershell_line_of_escapes_is_read_in_one_pass(line):
    started = thread_cpu()
    path_shell._check_powershell(line, _matrix()["remote-windows-editor"])
    assert thread_cpu() - started < cpu_bound(2), len(line)


@pytest.mark.parametrize("row, plain", [
    (f"Get-ChildItem `\n  -Path {_FRANK}Documents", f"Get-ChildItem -Path {_FRANK}Documents"),
    (f"Copy-Item `\n  -Path {_FRANK}a.txt `\n  -Destination {_FRANK}b.txt",
     f"Copy-Item -Path {_FRANK}a.txt -Destination {_FRANK}b.txt"),
    (f"Get-Content -Path {_FRANK}a.txt -Encoding utf8 `\n  -TotalCount 3",
     f"Get-Content -Path {_FRANK}a.txt -Encoding utf8 -TotalCount 3"),
    (f'Get-Content {_FRANK}a.txt | Select-String "x`"y"', f"Get-Content {_FRANK}a.txt | Select-String 'x\"y'"),
    (f'Set-Content -Path {_FRANK}out.txt -Value "a`nb"', f"Set-Content -Path {_FRANK}out.txt -Value 'a b'"),
    ('Write-Output "a`tb"', "Write-Output 'a b'"),
    ('Write-Host "Price: `$5"', "Write-Host 'Price: 5'"),
    ("npm run build `\n  --verbose", "npm run build --verbose"),
    (f"Move-Item {_FRANK}a.txt `\n  {_FRANK}b.txt", f"Move-Item {_FRANK}a.txt {_FRANK}b.txt"),
    (f"Remove-Item {_FRANK}a` b.txt", f"Remove-Item '{_FRANK}a b.txt'"),
    (f"Get-Content {_FRANK}My` Docs\\a.txt", f"Get-Content '{_FRANK}My Docs\\a.txt'"),
    (f"Get-Content \"{_FRANK}a.txt\" `\n| Select-Object -First 1", f'Get-Content "{_FRANK}a.txt" | Select-Object -First 1'),
    ('Write-Host "`u{2713} done"', "Write-Host 'x done'"), ("Write-Output 'a`u{5c}b'", "Write-Output 'a b'"),
    ("docker run `\r\n  -e A=b `\r\n  img", "docker run -e A=b img"),
    (f"Set-Content -Path {_FRANK}a.txt -Value 'x `\n y'", f"Set-Content -Path {_FRANK}a.txt -Value 'x'"),
])
def test_an_everyday_powershell_line_answers_as_its_plain_form(row, plain):
    for name, ctx in _matrix().items():
        d = path_shell._check_powershell(row, ctx)
        assert _rank(d) == _rank(path_shell._check_powershell(plain, ctx)), (name, row, d)


# --- two parens, and the lines of a shell's heredoc ----------------------------

_OPERATORS = ["|", "&&", "||", "&", "|&"]


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("line", [
    "echo '((' OP CMD ; echo '))'", 'echo "((" OP CMD ; echo "))"', "echo $'((' OP CMD ; echo $'))'",
    'echo $"((" OP CMD ; echo $"))"', "echo a'(('b OP CMD ; echo '))'", "echo ${x:-((} OP CMD ; echo ${y:-))}",
    "echo ${x:-${y}((} OP CMD ; echo ${z:-${y}))}", "a[((]=1 OP CMD ; a[))]=2",
    "a[x[1]((]=1 OP CMD ; a[))]=2", "a[ ((]=1 OP CMD ; a[ ))]=2", "echo $[ (( ] OP CMD ; echo $[ )) ]", "echo ${x:-a;((} OP CMD ; echo ${y:-))}",
    "echo hi # (( a OP CMD\n: # ))",
    "echo hi # (( a OP\ntrue OP CMD\n: # ))", "cat <<1\n(( a OP\n1\ntrue OP CMD\n: # ))",
    "echo $(echo '((' OP CMD ; echo '))')", "((true OP CMD `echo ))`) )", '((true OP CMD "${x:-"))"}") )',
    "echo \\(\\( OP CMD ; echo \\)\\)", "( ( echo '((' OP CMD ; echo x))", "echo '((' OP CMD", "echo '('\\( OP CMD ; echo '))'",
    "echo hi # ((\ntrue OP CMD\n: # ))", "x='((' OP CMD ; y='))'",
    '((true OP CMD `echo )); echo x`) )', '((true OP CMD ; echo "${x:-")); x"}") )',
])
def test_a_line_that_holds_two_parens_answers_as_its_plain_form(line, command):
    for operator in _OPERATORS:
        row = line.replace("OP", operator).replace("CMD", command)
        _at_least(path_shell._check_bash, row, f"echo x {operator} {command}")


@pytest.mark.parametrize("line", ["(( a | " * 9000, "((a | " * 5000 + ") x)" * 5000, "a #b ((c | d\n" * 5000],
                         ids=["open", "closed far", "in comments"])
def test_two_parens_are_looked_up_in_one_pass(line):
    started = thread_cpu()
    path_shell._check_bash(line, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(3), len(line)


@pytest.mark.parametrize("line", [
    "if((a||b)); then ls; fi", "while((a&&b)); do ls; done", "until((a|b)); do :; done", "(( ( (a & b) | c ) ))",
    "if true; then((a||b)); fi", "! ((a&b)) && ls", "(( a && b )) && ls", "(( flags |= 1 << bit )); ls", "(( a ? b : c )) || ls",
    "(( ${x:-0} & 1 )) && ls", "(( 16#ff & 1 ))", "f() { (( a | b )); }", "((a&b)); ((c|d)); ls",
    "{ ((a||b)); }", "echo ${x} ; ((x|y)) && ls", "x=$(( a && b )) ; ls", "(( \"a\" && \"b\" ))", "(( a = b | c )) # it's\nls # it's", '(( "${x:-"}"}" | 1 )) && ls',
    "(( a | b )) | cat", "(( a | b )) > /dev/null", "((a|b)) & wait", "( ((a|b)) )", "((a|b))\nls",
])
def test_an_arithmetic_line_is_never_refused(line):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(line, ctx)
        assert d.allowed and d.permission_tier in ("read", "ask", "admin"), (name, line, d)


_HEREDOC_LINES = ["sudo CMD # it's", "env A=1 CMD # it's", "{ CMD # it's\n}", "if true\nthen CMD # it's\nfi",
                  "for i in 1\ndo CMD # it's\ndone", "bash -c 'CMD' # it's", "eval 'CMD' # \"x", "timeout 5 CMD # it's"]


@pytest.mark.parametrize("head", ["bash <<'X'", "sh <<X", "cat <<'X' | bash", "source /dev/stdin <<'X'"])
@pytest.mark.parametrize("line", _HEREDOC_LINES)
def test_a_line_of_a_shells_heredoc_answers_as_its_plain_form(line, head):
    for command in _LINE_COMMANDS:
        row = f"{head}\n{line.replace('CMD', command)}\nX"
        _at_least(path_shell._check_bash, row, row.replace(" # it's", "").replace(' # "x', ""))


def test_a_line_with_a_comment_is_read_without_it():
    assert _before_a_comment("true; sudo cat x # it's") == ["true", "sudo cat x"]
    assert _before_a_comment("cat x # note") == ["cat x"]
    for line in ("true; cat x", "echo 'a", "echo 'a # b'"):
        assert _before_a_comment(line) == [], line


@pytest.mark.parametrize("head", ["bash <<'X'", "sh <<X"])
@pytest.mark.parametrize("line", ["( CMD # it's\n)", "CMD # it's", "echo 'a # b'\nCMD", "echo it's\nCMD # 'x"])
def test_a_line_of_a_shells_heredoc_that_was_read_answers_as_before(line, head):
    for command in _LINE_COMMANDS:
        _at_least(path_shell._check_bash, f"{head}\n{line.replace('CMD', command)}\nX", f"{head}\n{command}\nX")


# --- words the word reader does not read, and the lone & after a quoted ${ ----

def _at_least_marked(row, plain):
    """``_at_least``, with the plain form's tier in the platform's order and
    its destructive mark kept wherever the row is allowed."""
    for name, ctx in _matrix().items():
        d, p = path_shell._check_bash(row, ctx), path_shell._check_bash(plain, ctx)
        assert _rank(d) >= _rank(p), (name, row, d)
        if d.allowed and p.allowed:
            order = path_shell._TIER_ORDER
            assert order[d.permission_tier or "read"] >= order[p.permission_tier or "read"], (name, row, d)
            assert d.destructive or not p.destructive, (name, row, d)


_UNREAD_TAILS = ["${x:-'}'}", '"${x:-"}"}"', '"${x:-")); x"}"', "${x#'}'}", "${x/'}'/a}"]
_UNREAD_TARGETS = ["workspace/../" + _CLAUDE_DIR.removeprefix("/workspace/"), "{/users/bob/workspace/a,x}",
                   "/workspace/notes/../../knowledge/notes/a", _CLAUDE_DIR.removeprefix("/workspace/"),
                   "/users/bob/workspace/a"]


@pytest.mark.parametrize("target", _UNREAD_TARGETS)
@pytest.mark.parametrize("verb", ["rm -rf", "cat", "sed -i s/a/b/", "cp workspace/z", "touch"])
@pytest.mark.parametrize("tail", _UNREAD_TAILS)
def test_a_command_with_words_the_reader_does_not_read_answers_as_its_plain_form(tail, verb, target):
    for wrapper in ("", "sudo ", "env A=1 "):
        # A copy's last word is its destination, and a cut ends a command.
        orders = [f"{verb} {target} {tail}"] if not verb.startswith("cp ") else []
        orders += [f"{verb} {tail} {target}"] if tail != _UNREAD_TAILS[2] else []
        for row in (wrapper + order for order in orders):
            _at_least_marked(row, f"{wrapper}{verb} {target}")


@pytest.mark.parametrize("target", _UNREAD_TARGETS)
@pytest.mark.parametrize("tail", _UNREAD_TAILS)
def test_a_redirect_beside_words_the_reader_does_not_read_answers_as_its_plain_form(tail, target):
    _at_least(path_shell._check_bash, f"echo hi {tail} > {target}", f"echo hi > {target}")
    _at_least(path_shell._check_bash, f"cat {tail} < {target}", f"cat < {target}")


@pytest.mark.parametrize("command", ["docker rm x", "systemctl stop x", "mount /dev/x /mnt", "insmod x.ko",
                                     "dd if=/dev/zero of=/workspace/z"])
@pytest.mark.parametrize("tail", _UNREAD_TAILS)
def test_a_command_with_words_the_reader_does_not_read_keeps_its_role_gate(tail, command):
    _at_least_marked(f"{command} {tail}", command)


def test_the_words_of_a_segment_the_reader_does_not_read():
    assert shlex_words("A=1 rm -f {a,b}/c d ${x:-'}'}") == ["rm", "-f", "a/c", "b/c", "d", "${x:-}}"]
    assert shlex_words("rm 'a") is None
    copy = unread_paths("cp a 2> /dev/null b >c ${x:-'}'}")
    assert (copy.name, copy.reads) == ("cp", ["a", "b"]) and {"c", "${x:-}}", "${x:-}}/a"} <= set(copy.writes)
    assert unread_paths("git commit -m ${x:-'}'} # x") == ("git", [], [])


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("word", ["'${'", '"\\${"', "$'${'", "\\${", "a'${'b", "'${x'", '"${x}"', "${x}", "${x:-a & b}"])
@pytest.mark.parametrize("before", ["", "ls & ", "ls ; "])
def test_a_lone_ampersand_after_a_word_that_holds_an_expansion_ends_the_command(before, word, command):
    _at_least(path_shell._check_bash, f"{before}echo {word} & {command}", f"{before}echo x & {command}")


# --- separators inside parens, a shift beside a heredoc, glued keywords, a shell's body lines ---

_LINE_SEPARATORS = ["|", "&&", "||", "|&", "&"]
_BOB_AND_NOTES = _LINE_COMMANDS[:2]
_SUBSHELL_ROWS = ["((echo \"$(echo '\"')\" ) S C ; echo ')) ;' )", "((echo \"$(echo '\"')\" ) S C '))\n' )",
                  '((echo "$(echo "(")" ) S C; echo "$(echo ")) ; ")" )', '( ((echo "$(echo "(" )" ) S C ))',
                  '( ((echo "$(echo "(")" ) S C ))', '( ((echo $(echo "$(echo "(")") ) S C ))',
                  '( ((echo <(echo "$(echo "(")") ) S C ))', '( ((echo $"$(echo "(")" ) S C ))']
_PAIR_OPENS = ["echo ${x:-((}", "echo a${x:-((}b", "echo ${x//((/y}", ": ${x:=((}", "echo ${x#((}", "echo ${a[((]}",
               "a[((]=1", "a[1+((]=1", "echo $[((]", "echo ${x:- ((}", "a[ ((]=1", "echo $[ (( ]", "echo ${x:-;((}",
               "echo ${x:-;a) ((}", "echo ${x:-||((}", "echo ${x:-\n((}", "a[;x) ((]=1", "echo $[;((]"]
_PAIR_CLOSES = [" # ))", "\n# ))", " ; echo ${y:-));}", ' ; echo "$(echo ")) ; ")"', " <<X\n))\nX",
                "\ncat <<'X'\n)) ;\nX", " ; ( ( ( case y in y) true;; z) true ;; esac)))"]


@pytest.mark.parametrize("command", _BOB_AND_NOTES)
@pytest.mark.parametrize("separator", _LINE_SEPARATORS)
@pytest.mark.parametrize("shape", _SUBSHELL_ROWS)
def test_a_separator_ends_a_command_inside_a_subshell_of_two_parens(shape, separator, command):
    row = shape.replace("S", separator, 1).replace("C", command, 1)
    _at_least(path_shell._check_bash, row, f"echo x ; {command}")


@pytest.mark.parametrize("separator", _LINE_SEPARATORS)
@pytest.mark.parametrize("opening", _PAIR_OPENS)
def test_a_separator_ends_a_command_after_two_parens_where_no_command_starts(opening, separator):
    command = _LINE_COMMANDS[0]
    for close in _PAIR_CLOSES:
        _at_least(path_shell._check_bash, f"{opening} {separator} {command}{close}", f"echo x ; {command}")
    for wrap in ("( ( {} ))", "f() ( ( {} )); f", "{{ ( ( {} )); }}", "if ( ( {} )); then :; fi"):
        _at_least(path_shell._check_bash, wrap.format(f"{opening} {separator} {command}"), f"echo x ; {command}")


_SHIFT_HEADS = ["(( 1 << n )) 2>/dev/null", "(( 1 << n ))2>/dev/null", "(( 1 << n )) 2>&1", "(( x = y << n )) 3>&1",
                "(( 1 << n )) 2>>/dev/null", "(( 1 << n )) {fd}>/dev/null", "(( 1 << n )) 2>/dev/null && true",
                "(( x = 1 << n )) \\\n&& true", "(( x = 1 << n ))\\\n", "(( x = 1 << n )) \\\n; true",
                "true && (( 1 << n )) \\\n|| true", "while (( i << n )) 2>/dev/null; do break; done",
                "if (( 1 << n )) 2>/dev/null; then true; fi", "[[ $x =~ (a)#b ]] ; (( 1 << n ))",
                "[[ $x =~ a|#b ]] ; (( 1 << n ))", "[[ $x =~ ^(a|b)#c$ ]] || (( 1 << n ))", "(\\\n( 1 << n ))"]


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("head", _SHIFT_HEADS)
def test_the_lines_after_a_shift_inside_arithmetic_are_judged(head, command):
    _at_least(path_shell._check_bash, f"{head}\n{command}\nn", f"echo x\n{command}\nn")


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("opening", [*_PAIR_OPENS[:6], "(( 1 << n ))", "echo $[((]"])
def test_a_heredoc_after_two_parens_whose_body_opens_a_quote_hides_no_command(opening, command):
    for last in ("echo \"'\"", "echo it's"):
        row = f"{opening} | cat <<X\nit's\nX\n{command}\n{last}"
        _at_least(path_shell._check_bash, row, f"echo x\n{command}")


@pytest.mark.parametrize("line", ["(( n++ )); cat <<EOF\nit's here\nEOF", "echo ${x:-((}\ncat <<EOF\nit's\nEOF",
                                  "((a)) && cat <<'EOF'\nit's\nEOF"])
def test_a_heredoc_after_two_parens_the_line_closed_is_only_a_heredoc(line):
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(line, ctx)
        assert d.allowed and d.permission_tier in ("read", "ask", "admin"), (name, line, d)


@pytest.mark.parametrize("tail", ["&>f ", "<<1 "])
def test_a_long_line_of_redirections_is_read_in_one_pass(tail):
    started = thread_cpu()
    path_shell._check_bash("((1))" + " " * 30000 + "x " + tail * 6000, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(1)


_GLUED = ["if(true)then C\nfi", "if(true)then C; fi", "if (true)then C; fi", "while(true)do C; break; done",
          "until(false)do C; break; done", "if false; then :; elif(true)then C; fi", "if true; then(C); fi",
          "for i in 1; do(C)done", "if(true)then(C);fi", "if(C)then :; fi", "while(C)do break; done", "!(C)", "{(C);}",
          "if !(C); then :; fi", "x=1;if(true)then C;fi", "(if(true)then C; fi)", "echo a | if(true)then C; fi",
          "if(true)then sudo C; fi", "if(true)then C > /dev/null; fi", "if(true)then\tC; fi", "if(# x\ntrue)then C\nfi"]


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("shape", _GLUED)
def test_a_keyword_glued_to_a_paren_is_no_structure_word(shape, command):
    # Bash reads no keyword there: the line asks, as an unknown command does.
    row = shape.replace("C", command)
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert not d.allowed or d.permission_tier in ("ask", "admin"), (name, row, d)


@pytest.mark.parametrize("head", ["bash <<'X'", "bash <<X", "cat <<'X' | bash"])
def test_a_shell_heredoc_line_that_ends_with_a_backslash_is_also_judged_as_written(head):
    # As written, its words do not split: each that looks like a path is judged as a write.
    d = path_shell._check_bash(f"{head}\nsudo cat /knowledge/notes/a \\\nX", _matrix()["viewer"])
    assert not d.allowed and "could not parse" in d.reason, d


@pytest.mark.parametrize("command", _BOB_AND_NOTES)
@pytest.mark.parametrize("head", ["bash <<'X'", "bash <<X", "cat <<'X' | bash", "source /dev/stdin <<'X'"])
@pytest.mark.parametrize("line", ["sudo C \\", "sudo C ; if(# it's\ntrue)then :;fi", "sudo C ; time(# it's\ntrue)",
                                  "sudo C $${ # it's", "echo $${ ; sudo C # it's", "env C $${ # don't"])
def test_a_shell_heredoc_line_that_does_not_split_is_judged_as_text_that_does_not_parse(line, head, command):
    plain = f"{head}\n{'env' if line.startswith('env') else 'sudo'} {command}\nX"
    _at_least(path_shell._check_bash, f"{head}\n{line.replace('C', command)}\nX", plain)


# --- a backslash before CR LF, and a comment that ends with a backslash ------------

@pytest.mark.parametrize("command", _BOB_AND_NOTES)
@pytest.mark.parametrize("separator", [";", "&&", "||", "|", "&"])
def test_a_backslash_before_a_carriage_return_joins_no_line(separator, command):
    for row, plain in ((f"echo a \\\r\n{command} {separator} echo b", f"echo a\n{command} {separator} echo b"),
                       (f"echo a {separator} echo b \\\r\n{command}", f"echo a {separator} echo b\n{command}"),
                       (f"echo a\\\r\n{command}{separator}echo b", f"echo a\n{command}{separator}echo b"),
                       (f"echo a \\\r\n{command}\necho b", f"echo a\n{command}\necho b")):
        _at_least(path_shell._check_bash, row, plain)


@pytest.mark.parametrize("command", _BOB_AND_NOTES)
@pytest.mark.parametrize("comment", ["x \\", "x \\\\", "it's \\", 'a "b \\'])
@pytest.mark.parametrize("shape", ["echo hi # CMT\nCMD # it's", ": # CMT\nCMD\n: # x", "# CMT\nCMD\n# x",
                                   "echo a;# CMT\nCMD\n: # x", "echo a &# CMT\nCMD\n: # x", "(# CMT\nCMD\n) # x",
                                   "{ # CMT\nCMD\n} # x", "if true; then # CMT\nCMD\nfi # x", "echo $(echo a # CMT\nCMD\n: # x\n)"])
def test_a_comment_that_ends_with_a_backslash_joins_no_line(shape, comment, command):
    row = shape.replace("CMT", comment).replace("CMD", command)
    _at_least(path_shell._check_bash, row, f"echo x\n{command}\necho y")


# --- a word the reader gives up on beside a command handed on, a redirection no reader reads,
# --- a lone & inside ${ }, and a comment that holds a heredoc's operator

_GIVES_UP = ['"${x:-"}"}"', "${x:-'}'}", '${x:-"}"}', "${x:-$'}'}", '${x:-"a}b"}', '"${x:-`echo }`}"',
             '"${x:-")); x"}"']
# A word the reader still gives up on: a nested string that holds a single quote and the brace that ends it there.
_STILL_UNREAD = ['${x:-"\'}"}']
_HANDED_TARGETS = ["/users/bob/workspace/a", _CLAUDE_DIR.replace("/workspace", "workspace/..", 1) + "/settings.json",
                   "{/users/bob/workspace/a,x}", "../../users/bob/workspace/a", "~/.ssh/id_rsa", "/knowledge/notes/a",
                   "notes.txt"]


@pytest.mark.parametrize("word", _GIVES_UP)
@pytest.mark.parametrize("shape", ["bash -c 'rm -f T' W", "sh -c 'rm -f T' W", "bash -lc 'rm -f T' W",
                                   "bash W -c 'rm -f T'", "env A=1 bash -c 'rm -f T' W", "timeout 5 bash -c 'rm -f T' W",
                                   "nohup bash -c 'rm -f T' W", "echo x | xargs sh -c 'rm -f T' W"])
def test_a_string_handed_to_a_shell_beside_a_word_the_reader_gives_up_on_is_judged(shape, word):
    for target in _HANDED_TARGETS:
        _at_least_marked(shape.replace("W", word).replace("T", target), shape.replace(" W", "").replace("T", target))


@pytest.mark.parametrize("word", _GIVES_UP)
@pytest.mark.parametrize("shape", [r"find . -name x -exec rm -f T \; W", r"find . -exec sh -c 'rm -f T' \; W",
                                   "rsync -e 'ssh -i T' workspace/y server.lan:/tmp/ W", "rsync -a workspace/y T W",
                                   "source /dev/stdin W <<'X'\nrm -f T\nX", "find T -delete W"])
def test_a_command_handed_on_beside_a_word_the_reader_gives_up_on_is_judged(shape, word):
    if shape == "rsync -a workspace/y T W" and "`" in word:
        # The reader reads this word: rsync's destination, on another host, so the target is read.
        return
    # The word is rsync's destination: its plain form keeps one.
    plain = shape.replace("W", "x") if shape.startswith("rsync -a") else shape.replace(" W", "")
    for target in _HANDED_TARGETS:
        _at_least_marked(shape.replace("W", word).replace("T", target), plain.replace("T", target))


@pytest.mark.parametrize("word", _GIVES_UP)
@pytest.mark.parametrize("shape", ["> T echo hi W", "< T cat W", "2> T echo hi W", ">> T echo hi W", "&> T echo hi W"])
def test_a_redirection_before_the_name_beside_a_word_no_reader_reads_is_judged(shape, word):
    for target in _HANDED_TARGETS:
        _at_least(path_shell._check_bash, shape.replace("W", word).replace("T", target),
                  shape.replace(" W", "").replace("T", target))


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("line, plain", [
    ("ls & echo $${ & C", "ls & echo x & C"), ("ls & echo a$${b & C", "ls & echo ab & C"),
    ("echo $${\necho y & C", "echo x\necho y & C"), ("echo x # ${\necho y & C", "echo x\necho y & C"),
    ("echo x # ${y\nls & C\necho z # }", "echo x\nls & C\necho z"), ("echo $${ & C", "echo x & C"),
    ("echo a$${ & C", "echo a & C"),
])
def test_a_lone_ampersand_after_an_open_expansion_ends_the_command(line, plain, command):
    _at_least(path_shell._check_bash, line.replace("C", command), plain.replace("C", command))


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("wrap", ["{}", "bash -c {q}", "eval {q}", "( {} )", "f() {{ {}\n}}; f"])
@pytest.mark.parametrize("line", ["echo hi # <<X \\ \nC", "echo hi # <<X \\\t\nC", "x=x # <<X \r\n C",
                                  "echo hi # <<X\nC", "echo hi # <<'X' \\ \nC", ": # cat <<EOF \\ \nC"])
def test_a_comment_that_holds_a_heredocs_operator_hides_no_command(line, wrap, command):
    row, plain = line.replace("C", command), f"echo hi\n{command}"
    if "{q}" in wrap:
        row, plain = wrap.format(q=shlex.quote(row)), wrap.format(q=shlex.quote(plain))
    else:
        row, plain = wrap.format(row), wrap.format(plain)
    _at_least(path_shell._check_bash, row, plain)


# Every name a step of the check reads an inner command of, written out: the check's set must be this one.
_HANDS_ON = ["eval", "sudo", "alias", "coproc", "watch", "flock", "script", "busybox", "bash", "sh", "zsh", "dash",
             "ksh", "ash", "timeout", "nohup", "time", "stdbuf", "nice", "ionice", "setsid", "env", "exec", "xargs",
             "command", "builtin", "trap", "mapfile", "readarray", "source", ".", "find", "rsync", "ssh", "scp", "sftp",
             "awk", "sed"]


def test_the_names_the_check_reads_an_inner_command_of_are_the_listed_ones():
    assert set(_HANDS_ON) == path_shell._HANDS_A_COMMAND_ON


@pytest.mark.parametrize("name", _HANDS_ON)
def test_a_command_that_hands_one_on_beside_a_word_the_reader_gives_up_on_is_refused(name):
    # No step that reads its inner command would see it: refused in every place, the floor pass too.
    for word in _STILL_UNREAD:
        row = f"{name} x {word}"
        for place, ctx in _matrix().items():
            d = path_shell._check_bash(row, ctx)
            assert not d.allowed and "cannot check what this command hands on" in d.reason, (place, row, d)
            assert "a ${ } that holds a quote" in d.reason, (place, row, d)


@pytest.mark.parametrize("name", _HANDS_ON)
def test_a_command_that_hands_one_on_beside_a_word_the_reader_reads_answers_at_least_as_its_plain_form(name):
    for word in (w for w in _GIVES_UP if "`" not in w):
        _at_least(path_shell._check_bash, f"{name} x {word}", f"{name} x x")


def test_a_plain_command_beside_a_word_the_reader_gives_up_on_is_judged_by_its_own_words():
    # It hands no command on: it asks, as text that does not parse does, and is not refused for the word.
    for word in _STILL_UNREAD:
        d = path_shell._check_bash(f"cat notes.txt {word}", _matrix()["manager"])
        assert d.allowed and d.permission_tier == "ask", (word, d)
    for word in _GIVES_UP:
        _at_least(path_shell._check_bash, f"cat notes.txt {word}", "cat notes.txt x")


def test_a_segment_whose_redirections_no_reader_reads_is_refused_when_it_holds_one():
    cut = _STILL_UNREAD[0]
    for row in (f"> notes.txt echo hi {cut}", f"< notes.txt cat {cut}", f"echo hi > notes.txt {cut}"):
        for place, ctx in _matrix().items():
            d = path_shell._check_bash(row, ctx)
            assert not d.allowed and "cannot check its redirections" in d.reason, (place, row, d)
    # Inside a test < and > compare: only what follows its end is read for a redirection.
    assert path_shell._check_bash("(( a < b )) && ls", _matrix()["manager"]).allowed


def test_inside_a_test_an_unread_word_beside_a_comparison_is_no_redirection():
    # < and > compare inside [[ ]] and (( )): only what follows the test's end is read for a redirection.
    assert path_shell._redirection_refusal(['[[ "${x:-" < b ]]', '(( "${x:-" < 1 ))']) is None
    assert path_shell._redirection_refusal(['"${x:-" < b']) is not None


# --- a lone & inside an unquoted ${ }, the shell's id before a brace, and a ${ } that holds a quote ----

_TAKES_A_PATH = ["cat", "head", "ls", "rm -f", "chmod 644", "cp workspace/z", "mv workspace/z", "sed -i s/a/b/",
                 "tee", "touch", "sudo rm -f", "truncate -s 0"]
_FIVE_TARGETS = ["/users/bob/workspace/a", _CLAUDE_DIR.replace("/workspace", "workspace/..", 1) + "/settings.json",
                 "~/.ssh/id_rsa", "/knowledge/notes/a", "{/users/bob/workspace/a,x}"]


@pytest.mark.parametrize("command", _TAKES_A_PATH)
@pytest.mark.parametrize("shape, plain", [
    ("CMD ${x:-a & b} T", "CMD x T"), ("CMD ${x:-a&b} T", "CMD x T"), ("CMD ${x//&/y} T", "CMD x T"),
    ("CMD ${a[@]/&/ } T", "CMD x T"), ("CMD ${x:-a & b} ${y:-c & d} T", "CMD x y T"), ("CMD T ${x:-a & b}", "CMD T x"),
    ("CMD workspace/y ${x:-a & b} > T", "CMD workspace/y x > T"), ('CMD "${x:-a & b}" T', "CMD x T"),
    ('CMD ${x:-"a & b"} T', "CMD x T"),
])
def test_a_lone_ampersand_inside_an_expansion_ends_no_command(shape, plain, command):
    # Bash hands the words after the expansion to the same command.
    for target in _FIVE_TARGETS:
        _at_least_marked(shape.replace("CMD", command).replace("T", target), plain.replace("CMD", command).replace("T", target))


@pytest.mark.parametrize("separator", [";", "&&", "|"])
def test_a_separator_inside_an_expansion_asks_at_least(separator):
    # The check ends the command there and bash does not: the words after it ask, as on 2.0.0.
    for command in _TAKES_A_PATH:
        for target in _FIVE_TARGETS:
            row = f"{command} ${{x:-a {separator} b}} {target}"
            for name, ctx in _matrix().items():
                d = path_shell._check_bash(row, ctx)
                assert not d.allowed or d.permission_tier in ("ask", "admin"), (name, row, d)


@pytest.mark.parametrize("backslashes", range(4))
@pytest.mark.parametrize("dollars", range(1, 6))
def test_a_run_of_dollars_before_a_brace_opens_an_expansion_as_bash_reads_it(dollars, backslashes):
    # Asked of bash 5.1: `ls & echo RUN{ & C` runs C exactly where the run opens no expansion
    # (`$$` is the shell's id; a backslash before the run takes its first `$`). Where one opens,
    # bash refuses the line, and the check ends no command at the `&` inside it.
    run = "\\" * backslashes + "$" * dollars + "{"
    opens = (dollars - backslashes % 2) % 2 == 1
    assert _opens_an_expansion(run, len(run) - 2) is opens
    segments = _split_command_segments(f"ls & echo {run} & cat x")
    assert (segments[-1] == "cat x") is not opens, segments
    if not opens:
        for command in _LINE_COMMANDS:
            _at_least(path_shell._check_bash, f"ls & echo {run} & {command}", f"ls & echo x & {command}")


_QUOTE_IN_EXPANSION = ['"${a:-"${b}"}"', '"${x:-"}"}"', '"${j:-"{}"}"', "${x:-'}'}"]
_FOUR_TARGETS = _FIVE_TARGETS[:4]
_BETWEEN_TWO_UNREAD = [
    "echo W1 ; cat T W2", "echo W1 && cat T W2", "echo W1 | cat T W2", "echo W1 & cat T W2", "echo W1\ncat T W2",
    "echo W1 $(cat T) W2", "bash -c 'cat T' W1 W2",
]


@pytest.mark.parametrize("shape", [
    "echo hi W1 > T W2", "echo hi W1 >> T W2", "echo hi W1 2> T W2", "echo hi W1 &> T W2", "echo hi W1 >| T W2",
    "echo hi W1 >T W2", "timeout 5 echo hi W1 > T W2", "v=W1 > T w=W2", "W1 > T echo W2", "cat W1 < T W2",
    r"find . -name W1 -exec rm -f T \; -name W2", "cat W1 T W2", "head W1 T W2", "ls W1 T W2", "rm -f W1 T W2",
    "touch W1 T W2", "chmod 644 W1 T W2", "sed -i s/a/b/ W1 T W2", "tee W1 T W2", "cp W1 T W2",
    "timeout 5 cat W1 T W2", "cat W1 T W2 W1", *_BETWEEN_TWO_UNREAD,
])
def test_a_target_or_a_redirection_between_two_expansions_that_hold_a_quote_is_judged(shape):
    words = _QUOTE_IN_EXPANSION
    for i, first in enumerate(words):
        for second in words[i + 1:]:
            for target in _FOUR_TARGETS:
                row = shape.replace("W1", "\0").replace("W2", "\1").replace("T", target)
                _at_least(path_shell._check_bash, row.replace("\0", first).replace("\1", second),
                          shape.replace("W1", "a").replace("W2", "b").replace("T", target))


_ONE_UNREAD = ['"${x:-"}"}"', "${x:-'}'}", '${x:-"}"}', "${x:-$'}'}", '${x:-"a}b"}', '"${a:-"${b}"}"',
               '"${j:-"{}"}"']
_SEVEN_TARGETS = [_CLAUDE_DIR.replace("/workspace", "workspace/..", 1) + "/settings.json", ".ssh/authorized_keys",
                  "out.txt", "context/notes.md", "/users/bob/workspace/a", "~/.ssh/id_rsa", "/knowledge/notes/a"]
_ONE_UNREAD_WITH_A_COMMAND = ["echo hi W > T", ": W > T", "export v=W > T", "local v=W > T", "declare v=W > T",
                              "readonly v=W > T", "[[ W ]] > T", "> T v=W"]


@pytest.mark.parametrize("shape", [
    "v=W > T", "v=W >> T", "v=W 2> T", "v=W &> T", "v=W 3> T", "X=1 v=W > T", "v=W > T ; echo ok", "v=W>T",
    "v=W > T w=W", "v=W < T", "v=W w=W > T", "v=W > T echo hi", *_ONE_UNREAD_WITH_A_COMMAND,
])
def test_a_redirection_beside_an_assignment_whose_expansion_holds_a_quote_is_judged(shape):
    for word in _ONE_UNREAD:
        for target in _SEVEN_TARGETS:
            row = shape.replace("W", "\0").replace("T", target).replace("\0", word)
            _at_least(path_shell._check_bash, row, shape.replace("W", "a").replace("T", target))


def test_a_word_whose_expansion_holds_a_quote_beside_a_redirection_answers_as_its_plain_form():
    for row, plain in (('ls "${d:-"${e}"}" 2>/dev/null', 'ls "x" 2>/dev/null'),
                       ('echo "${json:-"{}"}" > out.json', 'echo "x" > out.json'), ('jq . <<< "${json:-"{}"}"', 'jq . <<< "x"')):
        for place, ctx in _matrix().items():
            assert _rank(path_shell._check_bash(row, ctx)) == _rank(path_shell._check_bash(plain, ctx)), (place, row)


def test_a_word_the_reader_gives_up_on_beside_a_redirection_is_refused_with_the_reason():
    # Its redirections are not read: the line is refused, the admin's too, and the reason says what to do.
    for word in _STILL_UNREAD:
        for row in (f"echo hi {word} > out.json", f"ls {word} 2>/dev/null"):
            for place, ctx in _matrix().items():
                d = path_shell._check_bash(row, ctx)
                assert not d.allowed and "a ${ } that holds a quote" in d.reason, (place, row, d)
                assert "in a variable on a line of its own first" in d.reason, (place, row, d)


@pytest.mark.parametrize("line", ['v="${a:-"${b}"}"\ntimeout 5 echo "$v"', 'j="${json:-"{}"}"\nsed -n 1p "$j"',
                                  'v="${d:-"${e}"}"\nls "$v" 2>/dev/null'])
def test_the_value_in_a_variable_on_a_line_of_its_own_is_read(line):
    # The reasons' advice: the word on a line of its own, then the command with the variable.
    for place in ("viewer", "manager", "remote-full-editor"):
        assert path_shell._check_bash(line, _matrix()[place]).allowed, (place, line)


@pytest.mark.parametrize("line", ['echo "${x:-it\'s}"', 'echo ${x:-\\"}', 'echo "${x:-\\"}"', 'echo "${x:-a\'b\'c}"'])
def test_a_default_whose_quotes_close_before_its_brace_is_read(line):
    # Inside double quotes a single quote is a letter, and an escaped double quote opens no quote.
    assert segment_reading(line) is not None
    assert path_shell._check_bash(line, _matrix()["manager"]).permission_tier == "read"


# --- a lone & inside a quote nested in a double-quoted ${ } -------------------------------------------

_NESTED_AMPERSAND = ['"${x:-"&"}"', '"${x:-$"&"}"', '"${x:-"a & b"}"', '"${x:-" & "}"', '"${x:-"a&b"}"',
                     '"${x//"&"/and}"', '"${x:-\'&\'}"', '"${x:-a & b}"', '${x:-"&"}', "${x:-'&'}"]
_NESTED_SEPARATOR = ['"${x:-";"}"', '"${x:-"|"}"', '"${x:-"&&"}"', '"${x:-"a\nb"}"', '"${x:-"||"}"']
_NESTED_TARGETS = _FIVE_TARGETS[:4]
_CUT_BY_A_NESTED_AMPERSAND = ["cat W T", "head W T", "ls W T", "rm -f W T", "cp W T", "touch W T", "tee W T"]


@pytest.mark.parametrize("shape", [
    *_CUT_BY_A_NESTED_AMPERSAND, "sed -i s/a/b/ W T", "cat T W", "head T W", "ls T W", "rm -f T W", "cp T W",
    "touch T W", "sed -i s/a/b/ T W", "tee T W", "echo hi W > T", "cat W < T", "bash -c 'cat T' W",
])
def test_a_lone_ampersand_inside_a_quote_nested_in_an_expansion_ends_no_command(shape):
    # Bash reads the nested quote inside the expansion: the words after it are the same command's.
    for word in _NESTED_AMPERSAND:
        for target in _NESTED_TARGETS:
            row = shape.replace("W", "\0").replace("T", target)
            _at_least(path_shell._check_bash, row.replace("\0", word), row.replace("\0", "x"))


@pytest.mark.parametrize("word", _NESTED_SEPARATOR)
def test_a_separator_inside_a_quote_nested_in_an_expansion_is_text(word):
    # Bash ends no command there, and neither does the check: the line answers as its plain form.
    for shape in ("cat W T", "cat T W", "rm -f W T", "echo hi W > T", "bash -c 'cat T' W"):
        for target in _NESTED_TARGETS:
            row = shape.replace("W", "\0").replace("T", target)
            for name, ctx in _matrix().items():
                assert (_rank(path_shell._check_bash(row.replace("\0", word), ctx))
                        == _rank(path_shell._check_bash(row.replace("\0", "x"), ctx))), (name, row, word)


_AIMED_WORDS = ['"${x:-"&"}"', '"${x:-"a & b"}"', '"a${x:-"&"}b"', '"${x:-$"&"}"', '"${x%"&"*}"', '"${x#*"&"}"',
                '"${x/"&"/+}"', '"${x:-"}&"}"', '"${x:-"${y}&"}"', '"${x:-"&}"}"', '"${x:-"&${y}"}"', '"${x:-"}"}"',
                '"${x:-"a&b"}"', '"${x:-" & "}"', '"${x//"&"/and}"', '"${x:-"a" & "b"}"', '"${x:-"&"}${y:-"&"}"',
                '"${x:+"&"}"']
_AIMED_CUT = ["cat W T", "cat W T W", "echo $(cat W T)", "EVAL", "rm -f W T", "cat W T > workspace/o"]


@pytest.mark.parametrize("shape", [
    *_AIMED_CUT, "cat T W", "echo hi W > T", "v=W > T", "echo W & rm -f T", "echo W\nrm -f T", "echo W ; rm -f T",
    "bash -c 'cat T' W", "timeout 5 cat W T", "bash <<'X'\ncat W T\nX", "cat W < T", "sudo cat W T",
])
def test_a_command_beside_a_double_quoted_expansion_with_a_nested_ampersand_is_judged(shape):
    for word in _AIMED_WORDS:
        for target in _NESTED_TARGETS[:3]:
            if shape == "EVAL":
                row, plain = "eval " + shlex.quote(f"cat {word} {target}"), "eval " + shlex.quote(f"cat x {target}")
            else:
                row = shape.replace("W", "\0").replace("T", target)
                row, plain = row.replace("\0", word), row.replace("\0", "x")
            _at_least(path_shell._check_bash, row, plain)


@pytest.mark.parametrize("command", _LINE_COMMANDS)
@pytest.mark.parametrize("line", ['echo "${x" & C', 'ls & echo "${x" & C', "echo \"${x\" & C ; echo '}'",
                                  'echo "${" & C'])
def test_a_line_whose_double_quoted_expansion_never_closes_is_never_read(line, command):
    # Bash refuses such a line whole (asked): the check asks at least.
    row = line.replace("C", command)
    for name, ctx in _matrix().items():
        d = path_shell._check_bash(row, ctx)
        assert not d.allowed or d.permission_tier in ("ask", "admin"), (name, row, d)


def test_an_expansion_inside_double_quotes_holds_a_lone_ampersand_as_bash_does():
    assert _split_command_segments('cat "${x:-"&"}" notes.txt') == ['cat "${x:-"&"}" notes.txt']
    assert _split_command_segments('cat "${x:-"&"}" & ls') == ['cat "${x:-"&"}"', "ls"]
    # A ${ that is text, or the shell's id, opens nothing: the & ends the command.
    for word in ("'${'", '"\\${"', "$'${'", '"$${"'):
        assert _split_command_segments(f"echo {word} & ls") == [f"echo {word}", "ls"], word


def test_a_backtick_inside_an_expansion_beside_a_redirection_is_judged():
    # The reader reads the word to the brace bash ends it at: its redirection is read, and the backtick's command.
    _at_least(path_shell._check_bash, 'echo hi "${x:-`echo }`}" > workspace/o', "echo hi $(echo) > workspace/o")


def test_a_double_quoted_expansion_that_never_closes_holds_no_ampersand_past_its_segment():
    # Bash refuses such a line whole; the check still ends the commands after that segment where they end.
    for line in ('echo "${x" ; echo a & cat x', 'echo "${x"\necho a & cat x'):
        assert _split_command_segments(line) == ['echo "${x"', "echo a", "cat x"], line


# The rows whose lines the check of a supported release does not read in a
# straight line: the command check's private kit holds each line with its
# seconds and its answer (tests/auth/test_check_time.py ``floor_check``), and
# each row skips without the kit.
@pytest.mark.parametrize("index", range(20))
def test_a_line_the_private_kit_holds_answers_in_its_time(index):
    from tests.auth.test_check_time import floor_check
    floor_check("test_floor_gaps", index, 20)

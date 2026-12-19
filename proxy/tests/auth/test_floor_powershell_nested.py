"""PowerShell's check reads what stands inside brackets (``auth/path_shell_powershell.py``): a command inside a
parenthesis, a subexpression, an array, a script block or a hash literal is a command of its own, and so is a
command that starts later in a statement. Whatever the check refuses of that command alone refuses the line, and a
destructive command there marks it. Of its own tier only the admin tier is the line's, so an everyday filter
answers as before."""

import base64
import dataclasses
import inspect
import sys
import tracemalloc

import pytest

from auth import path_shell, roles
from auth.path_shell_powershell import (
    _PS_MAX_BRACKETS,
    _check_powershell,
    _split_powershell_segments,
)
from tests._timing import cpu_bound, thread_cpu
from tests.auth.test_floor_corpus import _matrix
from tests.auth.test_floor_gaps import _PS_REFUSED

_FRANK, _SECRET = "C:\\Users\\frank\\notes.txt", "C:\\Users\\bob\\secret.txt"
_DEL = "Remove-Item -Recurse ~"
_LOOKS_ENCODED = "-e aaaaaaaaaaaaaaaa"
_NESTED = ("PowerShell denied: this command nests brackets more than 16 deep, which the check does not read. "
           "Split it into shorter commands, or put it in a script file.")
# A command that starts later in a statement, after every blank PowerShell counts, behind a string whose
# subexpression holds a quote or a bracket, and behind a braced variable whose name holds a bracket.
_LATER = ["if ($true) { }\u00a0CMD", "if ($true) { }\x0bCMD", "if ($true) { }\u3000CMD",
          "Measure-Command { if ($true) { }\u00a0CMD }", 'Measure-Command { if ("$("(")") { } CMD }',
          "Measure-Command { if (\"$('\"')\") { } CMD } # '", "Measure-Command { ${a(} = CMD }"]
_LATER_AFTER_AN_ASSIGNMENT = ["$x =\u00a0CMD", "$x =\x0cCMD", "$x =\u2003CMD"]
# A function nine brackets deep, as an agent writes one.
_FUNCTION = """function Get-OldVersions {
    param([string]$Root = '.')
    try {
        Get-ChildItem -Path $Root -Directory | ForEach-Object {
            $dir = $_
            Get-ChildItem -Path $dir.FullName -Filter package.json | ForEach-Object {
                $pkg = Get-Content $_.FullName -Raw | ConvertFrom-Json
                $pkg.dependencies.PSObject.Properties | Where-Object {
                    if ($_.Value -and ($_.Value.StartsWith('1.'))) {
                        Write-Host ("{0}: {1} {2}" -f $dir.Name, $_.Name, ($_.Value.Substring(0, 3)))
                    }
                }
            }
        }
    } catch {
        Write-Warning $_.Exception.Message
    }
}"""


def _encoded(command: str) -> str:
    return "powershell -EncodedCommand " + base64.b64encode(command.encode("utf-16-le")).decode()


def _places():
    """The matrix's places and its Windows place with a working folder, where a relative path is the folder's."""
    places = _matrix()
    places["remote-windows-workspace"] = dataclasses.replace(
        places["remote-windows-editor"], work_cwd="C:/Users/frank/OtoDock/agents/corpus-agent/users/alice/workspace")
    return places


def _answer(d) -> tuple:
    return (d.allowed, d.permission_tier if d.allowed else "", d.destructive)


@pytest.mark.parametrize("cmd", [
    f"echo ({_DEL})", f"echo $({_DEL})", f"echo @({_DEL})", f'echo "$({_DEL})"', f"$({_DEL})", f"({_DEL})",
    'Write-Host "done $(Remove-Item -Recurse $HOME)"', f'$x = "$({_DEL})"', f'echo "a$(Get-Date; {_DEL})b"',
    f'Write-Output "$(& {{ {_DEL} }})"', f"Measure-Command {{ {_DEL} }}", f"Get-Date | Where-Object {{ {_DEL} }}",
    f"1 | Sort-Object {{ {_DEL} }}", f"Get-Process | Select-Object @{{n='x';e={{{_DEL}}}}}",
    f"Get-Date | ForEach-Object {{ {_DEL} }}", f"Invoke-Command {{ {_DEL} }}", "if ($true) { Remove-Item -Recurse $HOME }",
    "foreach ($i in 1) { Remove-Item -Recurse $HOME }", f"while ($true) {{ {_DEL}; break }}", f"function f {{ {_DEL} }}; f",
    f"[void]({_DEL})", f"{{ {_DEL} }}.Invoke()", f"switch (1) {{ 1 {{ {_DEL} }} }}", "do { Remove-Item -Recurse $HOME } while ($false)",
    f"echo (echo (echo ({_DEL})))", f"$h = @{{ a = ({_DEL}) }}", f'Write-Host @"\n$({_DEL})\n"@',
    f'Write-Host @"\r\nnote\r\n$({_DEL})\r\n"@', f'Write-Host @"\nsay "hi # $({_DEL})\nok"\n"@', "echo " + "(" * 8 + _DEL + ")" * 8, f"powershell.exe -Command '& {{ {_DEL} }}'",
    'Write-Host "a $(Remove-Item -Recurse C:\\)"', "echo $(Remove-Item -Recurse $HOME\\*)", f"echo ({_DEL}",
    f"Get-ChildItem | ForEach-Object {{\n  # it is a file\n  {_DEL}\n}}",
    # A comment right after a closing bracket hides nothing on the lines after it.
    f"Write-Host (1)# it's\n{_DEL}\nWrite-Host 'x", f"if ($x) {{ 1 }}# it's\n{_DEL}\nWrite-Host 'x",
    # A command that starts later in a statement, a hash literal's value first.
    f"Write-Host @{{a = {_DEL}}}", f"$h = @{{ k = {_DEL} }}", f"$h = @{{ a = 1; b = {_DEL} }}",
    f"if ($true) {{ }} {_DEL}", f"& {{ param($p) {_DEL} }}", f"foreach ($l in {_DEL}) {{ }}", f"& {{ return {_DEL} }}",
    f"throw {_DEL}", f"echo ($x = {_DEL})", f"$null = {_DEL}", f"& {{ $null = {_DEL} }}", f"$x += {_DEL}",
    f"if ($a -eq 'x`') {{ }} {_DEL}", f"if (1) {{ }} elseif (2) {{ }} elseif (3) {{ }} elseif (4) {{ }} else {{ }} {_DEL}",
    f"if ($x = Write-Host a=b c=d e=f g=h) {{ }} {_DEL}",
    # A word that looks like an encoded command's switch hides nothing, and a real one is still read.
    f"{_DEL}; echo {_LOOKS_ENCODED}", f"{_DEL}; echo -e AAAAAAAAAAAAAAAAAAAA", f"echo ({_DEL}) {_LOOKS_ENCODED}",
    f"echo ({_DEL} {_LOOKS_ENCODED})", f"Get-Date | Where-Object {{ {_DEL} }} {_LOOKS_ENCODED}", _encoded(_DEL),
    # A part the reading as written cannot split, a closing sign of the other kind, a string's subexpression
    # that holds a closing sign, one of the six signs before a comment sign, a typographic quote.
    f"echo a # it's\nMeasure-Command {{ {_DEL} ; echo ' }}", f"echo ( Remove-Item -Recurse }} ~ )",
    f'echo "$( ")" ; {_DEL} )"', f"echo a\u2028#({_DEL})", f"echo a\x1c#({_DEL})", f"echo \u201c$({_DEL})\u201d",
    "echo " + "(" * 16 + _DEL + ")" * 16,
    *[line.replace("CMD", _DEL) for line in _LATER + _LATER_AFTER_AN_ASSIGNMENT], f"exit {_DEL}",
    f'echo ( @"\n$({_DEL})\n"@ )', f'echo (( @"\n$({_DEL})\n"@ ))',
    # Two commands joined by one ampersand are two commands: cmd runs both (asked on Windows 11 build 26100),
    # PowerShell 7 runs the first in the background and the second at once (its reference), Windows PowerShell
    # 5.1 refuses the line (asked, 5.1.26100), so each is judged as a command of its own.
    f"Get-Date & {_DEL}", f"Measure-Command {{ Get-Date & {_DEL} }}", f'powershell -Command "Get-Date & {_DEL}"',
    f"echo hi! & {_DEL}", f"echo a, & {_DEL}",
    # A sign before the ampersand that the reading took as a word's letter or a comment is no sign.
    *[f"echo a`{sign} & {_DEL}" for sign in ";|&(>"], f"echo a <# c #>& {_DEL}", f"echo a`>& {_DEL}",
])
def test_powershell_refuses_a_whole_delete_inside_brackets_in_every_context(cmd):
    for name, ctx in _places().items():
        d = _check_powershell(cmd, ctx)
        assert not d.allowed and d.reason == _PS_REFUSED, (name, cmd, d)


@pytest.mark.parametrize("row, plain", [
    (f"echo (Get-Content {_SECRET})", f"Get-Content {_SECRET}"), (f"echo (Remove-Item {_FRANK})", f"Remove-Item {_FRANK}"),
    (f"echo (Set-Content {_SECRET} hi)", f"Set-Content {_SECRET} hi"), (f'Write-Host "$(Set-Content {_SECRET} hi)"', f"Set-Content {_SECRET} hi"),
    (f'Write-Host "a $(Get-Content "{_SECRET}") b"', f"Get-Content {_SECRET}"), ("echo (Stop-Computer)", "Stop-Computer"),
    (f"Get-Date (Remove-Item {_FRANK})", f"Remove-Item {_FRANK}"), (f"1 | ? {{ Remove-Item {_FRANK} }}", f"Remove-Item {_FRANK}"),
    (f"Get-ChildItem | ForEach-Object {{ Get-Content {_SECRET} }}", f"Get-Content {_SECRET}"),
    (f'Write-Host @"\n$(Get-Content {_SECRET})\n"@', f"Get-Content {_SECRET}"), (f"echo $(Remove-Item {_FRANK})", f"Remove-Item {_FRANK}"),
    (f"echo @(Get-Content {_SECRET})", f"Get-Content {_SECRET}"), (f"$h = @{{ a = (Get-Content {_SECRET}) }}", f"Get-Content {_SECRET}"),
    ("if (Test-Path .\\build) { Remove-Item -Recurse .\\build }", "Remove-Item -Recurse .\\build"),
    ("Write-Output (otodock notify hello)", "otodock notify hello"), ('Write-Host "$(otodock chat send hi)"', "otodock chat send hi"),
    (f"echo (echo (Get-Content {_SECRET}))", f"Get-Content {_SECRET}"),
    *[(f"{head}\n{plain}\nWrite-Host 'x", plain) for head in ("Write-Host (1)# it's", "if ($x) { 1 }# it's")
      for plain in (f"Get-Content {_SECRET}", "Stop-Computer", "otodock chat send hi", f"Remove-Item {_FRANK}")],
    (f"$h = @{{ k = Get-Content {_SECRET} }}", f"Get-Content {_SECRET}"), ("Write-Host @{a = Stop-Computer}", "Stop-Computer"),
    (f"if ($true) {{ }} Get-Content {_SECRET}", f"Get-Content {_SECRET}"),
    (f"& {{ param($p) Get-Content {_SECRET} }}", f"Get-Content {_SECRET}"),
    (f"echo $(foreach ($l in Get-Content {_SECRET}) {{ $l }})", f"Get-Content {_SECRET}"),
    (f"echo ([string]$x = Get-Content {_SECRET})", f"Get-Content {_SECRET}"),
    (f"echo ($x += Get-Content {_SECRET})", f"Get-Content {_SECRET}"),
    (f"echo ($a, $b = Get-Content {_SECRET})", f"Get-Content {_SECRET}"),
    (f"Get-Content {_SECRET}; echo {_LOOKS_ENCODED}", f"Get-Content {_SECRET}"),
    (f"echo (Get-Content {_SECRET}) {_LOOKS_ENCODED}", f"Get-Content {_SECRET}"),
    (f"Stop-Computer; echo {_LOOKS_ENCODED}", "Stop-Computer"),
    (f"echo a # it's\nMeasure-Command {{ Get-Content {_SECRET} ; echo ' }}", f"Get-Content {_SECRET}"),
    ("echo ('x' > C:\\Users\\bob\\x.txt)", "Get-Date > C:\\Users\\bob\\x.txt"),
    *[(line.replace("CMD", plain), plain) for line in _LATER for plain in (f"Get-Content {_SECRET}", "Stop-Computer")],
    *[(line.replace("CMD", f"Get-Content {_SECRET}"), f"Get-Content {_SECRET}") for line in _LATER_AFTER_AN_ASSIGNMENT],
    (f"if ($true) {{ }} . Get-Content {_SECRET}", f"Get-Content {_SECRET}"),
    (f'echo ( @"\n$(Get-Content {_SECRET})\n"@ )', f"Get-Content {_SECRET}"),
    # A later command after a comment or a line carried on.
    (f"if ($true) {{ }} `\n{_DEL}", _DEL), (f"if ($true) {{ }} <# c #> {_DEL}", _DEL), (f"$x = <# = #> {_DEL}", _DEL),
    (f"Measure-Command {{ if ($true) {{ }} <# c #> Get-Content {_SECRET} }}", f"Get-Content {_SECRET}"),
    (f"Write-Host $(if ($true) {{ }} `\n{_DEL} <# it's #>) # '", _DEL),
    # Text PowerShell does not parse: the reading as written still finds the command.
    (f"( ${{a){_DEL} $( ", _DEL), (f"x (a=b c=d e=f g=h) ${{a){_DEL}", _DEL),
    ('cmd /c "echo hi & rd /s /q C:\\Users\\bob"', "rd /s /q C:\\Users\\bob"),
    ('cmd /c "dir & del /q C:\\Users\\bob\\notes.txt"', "del /q C:\\Users\\bob\\notes.txt"),
    (f"Get-Date & Get-Content {_SECRET}", f"Get-Content {_SECRET}"), (f"echo hi! & Get-Content {_SECRET}", f"Get-Content {_SECRET}"),
    (f"echo a <# c #>& Get-Content {_SECRET}", f"Get-Content {_SECRET}"),
    ('cmd /c "echo done! & rd /s /q C:\\Users\\bob"', "rd /s /q C:\\Users\\bob"),
    ('cmd /c "echo a, & del /q C:\\Users\\bob\\notes.txt"', "del /q C:\\Users\\bob\\notes.txt"),
])
def test_powershell_refuses_inside_brackets_what_the_command_alone_refuses(row, plain):
    for name, ctx in _places().items():
        d, alone = _check_powershell(row, ctx), _check_powershell(plain, ctx)
        if not alone.allowed:
            assert not d.allowed, (name, row, d)
        elif alone.destructive:
            assert not d.allowed or d.destructive, (name, row, d)


@pytest.mark.parametrize("row, plain", [
    ("Get-ChildItem | Where-Object { $_.Length -gt 1mb }", "Get-ChildItem | Where-Object { x }"),
    ("Get-ChildItem -Recurse | Where-Object { $_.Extension -eq '.log' }", "Get-ChildItem -Recurse | Where-Object { x }"),
    ("Get-Process | Where-Object { $_.CPU -gt 100 } | Sort-Object CPU", "Get-Process | Where-Object { x } | Sort-Object CPU"),
    ("Get-ChildItem | ForEach-Object { $_.Name }", "Get-ChildItem | ForEach-Object { x }"),
    ("Get-ChildItem | Select-Object Name, @{n='MB';e={$_.Length / 1mb}}", "Get-ChildItem | Select-Object Name, @{n=x;e={x}}"),
    ("Get-ChildItem | Sort-Object { $_.LastWriteTime }", "Get-ChildItem | Sort-Object { x }"),
    ('Write-Host "Today is $(Get-Date)"', 'Write-Host "Today is $(x)"'),
    ('Write-Host "Files: $((Get-ChildItem).Count)"', 'Write-Host "Files: $(x)"'), ("(Get-Date).Year", "(x).Year"),
    ("$n = (Get-ChildItem).Length", "$n = (x).Length"), ("$x = $(Get-Location)", "$x = $(x)"),
    ("Measure-Command { npm run build }", "Measure-Command { x }"),
    ("foreach ($f in Get-ChildItem *.log) { Write-Host $f.Name }", "foreach (x) { x }; Get-ChildItem *.log"),
    ("Get-ChildItem | ? { $_.PSIsContainer }", "Get-ChildItem | ? { x }"), ("[math]::Round(1.55, 1)", "[math]::Round(x)"),
    ('Write-Host ("a" + "b")', "Write-Host (x)"), ("$env:PATH -split ';' | Where-Object { $_ -like '*node*' }",
                                                  "$env:PATH -split ';' | Where-Object { x }"),
    ("Invoke-Command -ScriptBlock { Get-Date }", "Invoke-Command -ScriptBlock { x }"), ("Start-Job { Get-ChildItem }", "Start-Job { x }"),
    ("if ($LASTEXITCODE -ne 0) { exit 1 }", "if (x) { x }"), ('Write-Host "$($env:USERNAME) is here"', 'Write-Host "$(x) is here"'),
    ("Copy-Item .\\a.txt (Join-Path . 'b.txt')", "Copy-Item .\\a.txt (x)"), ("1..5 | ForEach-Object { $_ * 2 }", "1..5 | ForEach-Object { x }"),
    ("Get-Process | Where-Object { $_.Name -match 'node' } | Stop-Process -WhatIf", "Get-Process | Where-Object { x } | Stop-Process -WhatIf"),
    ("Write-Host ('{0} files' -f (Get-ChildItem).Count)", "Write-Host (x)"), ("if ($x) { Get-Date } else { Get-Location }", "if (x) { x } else { x }"),
    ("$a = (Get-Date).AddDays(-1)", "$a = (x).AddDays(x)"), ("Invoke-Command -ComputerName srv { Get-Service }", "Invoke-Command -ComputerName srv { x }"),
    ('$s = @"\nToday is $(Get-Date)\n"@', '$s = @"\nToday is $(x)\n"@'),
    ('Write-Host "at $(Get-Date); Remove-Item -Recurse ~ is a sentence"', 'Write-Host "x"'),
    ('Write-Host "at $(Get-Date; npm --version; Get-Date) done"', 'Write-Host "x"'),
    # Text that runs no command: a single-quoted string, an escaped sign, a here-string of the single kind.
    ("Write-Host '$(Remove-Item -Recurse ~)'", "Write-Host 'x'"), ('Write-Host "`$(Remove-Item -Recurse ~)"', 'Write-Host "x"'),
    ("Write-Host @'\n$(Remove-Item -Recurse ~)\n'@", "Write-Host @'\nx\n'@"),
    # A quote sign a part holds alone is no refusal: the line's quotes are read whole.
    ("foreach ($f in Get-ChildItem) {\n  # don't touch the logs\n  Write-Host $f\n}\n# that's all",
     "foreach ($f in Get-ChildItem) {\n  # dont touch the logs\n  Write-Host $f\n}\n# thats all"),
    ("echo (Get-Date", "echo (x"), ("echo " + "(" * 8 + "Get-Date" + ")" * 8, "echo (x)"),
    # A string a part starts with is no command's name.
    ('Write-Host ("Stop-Service failed: " + $svc)', "Write-Host (x)"), ("$names = @('Stop-Service', 'Start-Service')",
                                                                        "$names = @(x)"),
    ("Write-Host \u201cStatus = Stop-Computer\u201d", "Write-Host x"),
    ("if (-not (Test-Path .\\out)) { New-Item -ItemType Directory .\\out | Out-Null }",
     "if (x) { x }; New-Item -ItemType Directory .\\out"),
    # Deep honest lines: a hash literal, arithmetic and a function as an agent writes one.
    ("$body = " + "@{ a = " * 8 + "1" + " }" * 8 + " | ConvertTo-Json -Depth 10",
     "$body = @{ a = 1 } | ConvertTo-Json -Depth 10"),
    ("$body = " + "@{ a = " * 10 + "1" + " }" * 10 + " | ConvertTo-Json -Depth 12",
     "$body = @{ a = 1 } | ConvertTo-Json -Depth 12"),
    ("Write-Host " + "(" * 9 + "1+" * 9 + "1" + ")" * 9, "Write-Host (1+1)"),
    (_FUNCTION, "function f { x }\nGet-ChildItem -Path $Root -Directory\nGet-Content $_.FullName -Raw\nWrite-Host x"),
    ("Write-Host " + "(" * 17 + ")" * 17, "Write-Host"),
    # The call sign and a stream's merge.
    ("& npm run build", "npm run build"), ("$out = & python -c 'print(1)' 2>&1", "$out = python -c 'print(1)'"),
    ("git log --oneline 2>&1 | Select-Object -First 5", "git log --oneline | Select-Object -First 5"),
    ("Get-ChildItem *.ps1 | ForEach-Object { & $_.FullName }", "Get-ChildItem *.ps1 | ForEach-Object { x }"),
])
def test_powershell_answers_an_everyday_line_with_brackets_as_before(row, plain):
    for name, ctx in _places().items():
        assert _answer(_check_powershell(row, ctx)) == _answer(_check_powershell(plain, ctx)), (name, row)


@pytest.mark.parametrize("row, plain", [
    (f"echo (Get-Content {_SECRET})", f"Get-Content {_SECRET}"), (f"echo (Remove-Item {_FRANK})", f"Remove-Item {_FRANK}"),
    ("echo (Stop-Computer)", "Stop-Computer"), (f'Write-Host "$(Set-Content {_SECRET} hi)"', f"Set-Content {_SECRET} hi"),
    ("echo (Get-Content ~/.ssh/id_rsa)", "Get-Content ~/.ssh/id_rsa"),
    *[(row, _DEL) for row in (f"echo ({_DEL})", f"echo $({_DEL})", f"echo @({_DEL})", f'echo "$({_DEL})"',
                              f"Measure-Command {{ {_DEL} }}", f"$h = @{{ a = {_DEL} }}", f'Write-Host @"\n$({_DEL})\n"@',
                              f"if ($true) {{ }} {_DEL}", f"{_DEL}; echo {_LOOKS_ENCODED}")],
])
def test_powershell_keeps_the_floor_alone_inside_brackets_for_an_admin_on_an_admin_agent(row, plain):
    places = {name: ctx for name, ctx in _matrix().items() if ctx.is_admin_agent and roles.is_admin(ctx.role)}
    assert places
    for name, ctx in places.items():
        assert _answer(_check_powershell(row, ctx)) == _answer(_check_powershell(plain, ctx)), (name, row)


@pytest.mark.parametrize("cmd", ["echo " + "(" * 17 + "Get-Date" + ")" * 17, "echo " + "{" * 17 + "Get-Date" + "}" * 17,
                                 'Write-Host "' + "$(" * 17 + "Get-Date" + ")" * 17 + '"', "echo " + "(" * 17 + _DEL,
                                 "$body = " + "@{ a = " * 17 + "1" + " }" * 17,
                                 'echo @"\n' + '$(@"\nab' * 41,
                                 "echo " + "(" * 9 + "powershell -c '" + "(" * 9 + "Get-Date" + ")" * 9 + "'" + ")" * 9])
def test_powershell_refuses_a_command_nested_past_the_bound(cmd):
    for name, ctx in _matrix().items():
        d = path_shell._check_powershell(cmd, ctx)
        assert not d.allowed and d.reason == _NESTED, (name, d)


@pytest.mark.parametrize("opening", ["(", "{"])
def test_powershell_refuses_unclosed_brackets_at_the_doors_size_as_nested_too_deep(opening):
    # 1 MiB, the largest command the door takes: the bound's own refusal, in about a second on the
    # reference machine.
    line = "Write-Host " + opening * ((1 << 20) - 64 - len("Write-Host "))
    d = _check_powershell(line, _matrix()["remote-windows-editor"])
    assert not d.allowed and d.reason == _NESTED, d


@pytest.mark.parametrize("opening", ["(", "{"])
def test_powershell_reads_unclosed_brackets_past_the_bound_in_the_same_memory(opening):
    # The nearer reading stops at the first text past the bound, so twice the line takes no more memory: about
    # one kilobyte at either size, where each open bracket it kept took about a hundred bytes.
    def peak(size):
        line = "Write-Host " + opening * size
        tracemalloc.start()
        try:
            _split_powershell_segments(line, own_reading=True, parts=[], deepest=[0])
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    once, twice = peak(256 * 1024), peak(512 * 1024)
    assert once < 64 * 1024 and twice < once + 4096, (once, twice)


def test_powershell_names_the_bracket_bound_and_a_way_out_when_it_refuses():
    assert f"more than {_PS_MAX_BRACKETS} deep" in _NESTED and "put it in a script file" in _NESTED


def test_powershell_reads_a_nest_to_the_bound_once_a_level():
    # Seventeen short readings, a few milliseconds: a reading that took every inner part at every level would read
    # the innermost text once for each of its sixty-five thousand paths.
    started = thread_cpu()
    _check_powershell("echo " + "(" * 16 + "Get-Date" + ")" * 16, _matrix()["remote-windows-editor"])
    assert thread_cpu() - started < cpu_bound(0.5)


def test_powershell_answers_here_strings_inside_each_other_without_an_error():
    # Each level of brackets costs the check a few calls at most, so a line nested past the bound is answered
    # however many here-strings open inside each other, with little room left to call into.
    line = 'echo @"\n' + '$(@"\nab' * 301
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(len(inspect.stack(0)) + 150)
    try:
        answers = {name: _check_powershell(line, ctx) for name, ctx in _matrix().items()}
    finally:
        sys.setrecursionlimit(limit)
    for name, d in answers.items():
        assert not d.allowed and d.reason == _NESTED, (name, d)


def test_powershell_allows_a_write_of_the_working_folder_inside_a_block():
    places = _places()
    for line in ("Measure-Command { Set-Content .\\a.txt hi }", "echo (New-Item -ItemType Directory .\\out)"):
        assert _check_powershell(line, places["remote-windows-workspace"]).allowed, line
        assert not _check_powershell(line, places["remote-windows-editor"]).allowed, line


@pytest.mark.parametrize("line, statements", [
    ("Get-Date & Get-Location", ["Get-Date", "Get-Location"]), ("(Get-Date) & Get-Location", ["(Get-Date)", "Get-Location"]),
    ("Get-Date | Sort-Object & Get-Location", ["Get-Date", "Sort-Object", "Get-Location"]),
    ("Get-Date 2>&1", ["Get-Date 2>&1"]), ("Get-Date *>&1", ["Get-Date *>&1"]), ("cmd /c dir 3>&1 2>&1", ["cmd /c dir 3>&1 2>&1"]),
    ("& git status", ["& git status"]), ("$x = & git status", ["$x = & git status"]), ("(& git status)", ["(& git status)"]),
    ("{ & git status }", ["{ & git status }"]), ("@(1, & git status)", ["@(1,", "git status)"]), ("!& git status", ["!", "git status"]),
    ("Get-Date; & git status", ["Get-Date", "& git status"]), ("Get-Date | & { $_ }", ["Get-Date", "& { $_ }"]),
    ("Get-Date\n& git status", ["Get-Date", "& git status"]),
    ("echo a`; & git status", ["echo a`;", "git status"]), ("echo a`>& git status", ["echo a`>", "git status"]),
    ("echo a= & git status", ["echo a=", "git status"]), ("$x += & git status", ["$x += & git status"]),
    ("if ($x = & git status) { }", ["if ($x = & git status) { }"]), ("$x[0] = & git status", ["$x[0] = & git status"]),
    ("$x = `a & git status", ["$x = `a", "git status"]), ("echo a>`a& git status", ["echo a>`a", "git status"]),
    ("$x = 'a' & git status", ["$x = 'a'", "git status"]), ('$x = "a" & git status', ['$x = "a"', "git status"]),
    ("& & git status", ["& & git status"]),
    ("$x = echo a= & git status", ["$x = echo a=", "git status"]), ("$x.a -= & git status", ["$x.a -= & git status"]),
])
def test_powershell_ends_a_statement_at_a_lone_ampersand_after_a_pipeline(line, statements):
    # A lone ampersand after a pipeline ends a statement, as cmd's separator and PowerShell 7's background sign
    # do; the call sign and a stream's merge stay whole, in the reading as written and in the nearer one.
    assert _split_powershell_segments(line) == statements
    assert _split_powershell_segments(line, own_reading=True) == statements


@pytest.mark.parametrize("line, statements", [
    ("echo a><# c #>& git status", ["echo a>", "git status"]), ("$x = <# c #> & git status", ["$x =   & git status"]),
    ("$x = @'\na\n'@ & git status", ["$x = 'a'", "git status"]), ("$x = ${a} & git status", ["$x = ${a}", "git status"]),
    ("${a} = & git status", ["${a} = & git status"]), ("$x = () & git status", ["$x = ()", "git status"]),
])
def test_powershell_nearer_reading_judges_a_lone_ampersand_by_what_it_took(line, statements):
    # A comment is a blank, and a here-string, a braced variable and a closed bracket are what came before the sign.
    assert _split_powershell_segments(line, own_reading=True) == statements


@pytest.mark.parametrize("row, plain", [
    ("echo (Stop-Computer)", "Stop-Computer"), ("Measure-Command { Restart-Service spooler }", "Restart-Service spooler"),
    ("Write-Host @{a = Stop-Computer}", "Stop-Computer"), ("Write-Host $(if ($x) { } Stop-Computer)", "Stop-Computer"),
    ("Get-Date & Stop-Computer", "Stop-Computer"), ("echo done! & Stop-Computer", "Stop-Computer"),
])
def test_powershell_answers_a_host_command_inside_brackets_with_its_own_tier(row, plain):
    for name, ctx in _places().items():
        assert _answer(_check_powershell(row, ctx)) == _answer(_check_powershell(plain, ctx)), (name, row)


@pytest.mark.parametrize("row", ["Get-Date & CMD", "echo a= & CMD", "echo a`; & CMD", "echo hi! & CMD",
                                 "$x = echo a= & CMD"])
@pytest.mark.parametrize("plain", ["Invoke-WebRequest http://example.com", "Stop-Computer"])
def test_powershell_answers_the_command_after_a_lone_ampersand_with_its_own_tier(row, plain):
    for name, ctx in _places().items():
        d = _check_powershell(row.replace("CMD", plain), ctx)
        assert _answer(d) == _answer(_check_powershell(plain, ctx)), (name, row, plain)


@pytest.mark.parametrize("cmd", [
    "Measure-Command { Remove-Item .\\old.txt }", "echo (Remove-Item .\\old.txt)", "if ($true) { } Remove-Item .\\old.txt",
    "Get-ChildItem | ForEach-Object { Remove-Item .\\a.txt }", "$h = @{ a = Remove-Item .\\a.txt }",
])
def test_powershell_answers_no_destructive_line_as_a_read(cmd):
    for name, ctx in _places().items():
        d = _check_powershell(cmd, ctx)
        assert not d.allowed or not d.destructive or d.permission_tier != "read", (name, cmd, d)
    assert _check_powershell(cmd, _places()["remote-windows-workspace"]).destructive


@pytest.mark.parametrize("row, alone", [
    ("powershell -EncodedCommand " + base64.b64encode("Get-Date".encode("utf-16-le")).decode(), "Get-Date"),
    (f"Get-Date; echo {_LOOKS_ENCODED}", "Get-Date"), ("Get-Date; echo -e " + "A" * 20, "Get-Date"),
])
def test_powershell_asks_for_an_encoded_command_or_its_switch(row, alone):
    for name, ctx in _places().items():
        d = _check_powershell(row, ctx)
        if ctx.is_admin_agent and roles.is_admin(ctx.role):
            assert _answer(d) == _answer(_check_powershell(alone, ctx)), (name, d)
        else:
            assert d.allowed and d.permission_tier == "ask", (name, d)


@pytest.mark.parametrize("size", [64 * 1024, 120 * 1024])
@pytest.mark.parametrize("unit, head, tail", [
    ("{ Get-Date } ", "Write-Host ", ""), ("(Get-Date) ", "Write-Host ", ""), ("$(Get-Date) ", 'Write-Host "', '"'),
    ("@{a=1} ", "Write-Host ", ""), ("@(1) ", "Write-Host ", ""), ("$(Get-Date) ", 'Write-Host @"\n', '\n"@'),
    ("Get-Date; ", "Write-Host { ", " }"), ("(", "Write-Host ", ""), ("{", "Write-Host ", ""),
], ids=["blocks", "parentheses", "subexpressions", "hash-literals", "arrays", "a-here-string", "a-block-of-statements",
        "unclosed-parentheses", "unclosed-blocks"])
def test_powershell_reads_a_long_line_of_brackets_in_one_pass(unit, head, tail, size):
    # Each row costs at most about 0.3 seconds on the reference machine: the bound keeps a loaded
    # box green.
    line = head + unit * ((size - len(head) - len(tail)) // len(unit)) + tail
    started = thread_cpu()
    _check_powershell(line, _matrix()["remote-windows-editor"])
    assert thread_cpu() - started < cpu_bound(1), size


@pytest.mark.parametrize("unit, head, tail", [
    ("()", "Write-Host ", ""), ("{ Get-Date } ", "Write-Host ", ""), ("$(Get-Date) ", 'Write-Host "', '"'),
], ids=["empty-parentheses", "blocks", "subexpressions"])
def test_powershell_reads_twice_the_brackets_in_twice_the_time(unit, head, tail):
    # The best of three at 128 KB and at 256 KB, about 0.2 and 0.4 seconds on the reference machine: a reading
    # that grows with the square of the line takes four times as long at twice the length.
    ctx = _matrix()["remote-windows-editor"]

    def best(size):
        line = head + unit * ((size - len(head) - len(tail)) // len(unit)) + tail
        times = []
        for _ in range(3):
            started = thread_cpu()
            _check_powershell(line, ctx)
            times.append(thread_cpu() - started)
        return min(times)

    once, twice = best(128 * 1024), best(256 * 1024)
    assert twice < 2.6 * once + 0.01, (once, twice)


@pytest.mark.parametrize("make, size", [
    (lambda size: "$x =" + "#" * (size - 4), 32 * 1024), (lambda size: "$a = b; " * (size // 8), 64 * 1024),
], ids=["after-an-assignment", "many-assignments"])
def test_powershell_reads_twice_the_assignments_in_twice_the_time(make, size):
    # The best of three at each size, about 0.05 and 0.1 seconds after an assignment, 0.17 and 0.33 seconds for the
    # assignments, on the reference machine: each later command is looked for once, so twice the line takes twice
    # the time.
    ctx = _matrix()["remote-windows-editor"]

    def best(line):
        times = []
        for _ in range(3):
            started = thread_cpu()
            _check_powershell(line, ctx)
            times.append(thread_cpu() - started)
        return min(times)

    once, twice = best(make(size)), best(make(2 * size))
    assert twice < 2.6 * once + 0.01, (once, twice)

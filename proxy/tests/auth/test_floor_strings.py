"""A string a second evaluation reads, which the outer shell fills in before it
does: each row in every place of the floor corpus (``test_floor_corpus.py``),
beside the string written out or as the same line in single quotes."""

import pytest

from auth import path_shell
from tests._timing import cpu_bound, thread_cpu
from tests.auth.test_floor_corpus import _matrix

_T = "/users/bob/workspace/a"
_X = f"x='a; cat {_T}'; "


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


# --- the roads: a shell's -c string, eval, alias ------------------------------------------------------------

_ROADS = ['bash -c S', 'sh -c S', 'dash -c S', 'ash -c S', '/bin/bash -c S', 'bash -lc S', 'bash -ec S',
          'bash -o errexit -c S', 'env bash -c S', 'timeout 5 bash -c S', 'nohup sh -c S', 'setsid bash -c S',
          'stdbuf -oL bash -c S', 'time bash -c S', 'nice bash -c S', 'exec bash -c S', 'command bash -c S',
          'coproc bash -c S', 'eval S', 'command eval S', 'builtin eval S', 'eval -- S', '( bash -c S )',
          'if true; then bash -c S; fi', 'true | bash -c S', 'bash -c S ; echo done', 'bash -c "bash -c S"',
          "bash -c 'eval S'", 'case a in a) bash -c S ;; esac', 'for v in a; do eval S; done']
_MARKS = ['$x', '${x}', '${x:-a}', '$1', '$@', '$*', '$0', '$_', '${#a[$x]}', '$(echo a)']
_QUOTING = ['"echo M"', 'echo\\ M', "'echo '\"M\"", '"echo \'M\'"']


def _filled(road, quoting, mark):
    """The road with the string in it, or None where the road's own single
    quotes would leave the mark in single quotes: no fill then."""
    word = quoting.replace("M", mark)
    if "'" in road and "'" in word:
        return None
    if '"' in road and '"' in word:
        word = word.replace('"', '\\"')
    return _X + road.replace("S", word)


_FILLED = [row for row in (_filled(r, q, m) for r in _ROADS for q in _QUOTING for m in _MARKS) if row]


@pytest.mark.parametrize("row", _FILLED)
def test_a_string_the_outer_shell_fills_in_asks_at_least(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row", [
    _X + 'alias z="echo $x"', "x='ls=cat " + _T + "'; alias \"$x\"", _X + "alias -- \"$x\"", 'alias $x',
    _X + "bash -c 'eval \"echo $1\"' _ \"$x\"", 'bash -c echo\\ x*', 'eval echo x*', 'eval echo ~',
    'bash -c echo\\ [ab]', 'eval echo ~$USER', 'bash -c "echo $HOME"', "x='$(cat " + _T + ")'; bash -c \"echo \\\"$x\\\"\""])
def test_a_filled_string_of_another_form_asks_at_least(row):
    _asks_at_least(row)


# --- the command trap or mapfile -C keeps ---------------------------------------------------------------------

_KEPT = ['trap S EXIT', 'trap -- S EXIT', 'trap S INT TERM', 'mapfile -C S -c 1 arr < /dev/null',
         'readarray -t -C S -c 1 a < f', 'mapfile -c 1 -C S a < f', 'mapfile -tC S -c 1 a < f']


@pytest.mark.parametrize("row", [row for row in (_filled(r, q, m) for r in _KEPT for q in _QUOTING for m in _MARKS)
                                 if row])
def test_a_kept_command_the_outer_shell_fills_in_asks_at_least(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row, plain", [
    ("tmp=f; trap 'rm -f \"$tmp\"' EXIT", "trap 'rm -f f' EXIT"), ("trap - EXIT", "trap - EXIT"),
    ("trap -p", "trap -p"), ("mapfile -C 'echo \"$1\"' -c 1 a < f", "mapfile -C 'echo x' -c 1 a < f")])
def test_a_kept_command_only_the_inner_shell_fills_in_answers_as_written_out(row, plain):
    _as_plain(row, plain)


# --- xargs: the string it replaces, inside a string a shell reads ----------------------------------------------

_XARGS = ["xargs -I{} sh -c S", "xargs -I {} sh -c S", "xargs -i sh -c S", "xargs --replace sh -c S",
          "xargs -tI {} sh -c S", "xargs -0I{} sh -c S", "xargs -I{} env sh -c S", "xargs -I{} timeout 5 bash -c S",
          "xargs -I{} nohup sh -c S", "xargs -L1 -I{} bash -c S"]


@pytest.mark.parametrize("road", _XARGS)
@pytest.mark.parametrize("word", ["'echo {}'", '"echo {}"', "'cat {} ; echo'", "'echo x{}y'"])
def test_a_string_xargs_fills_in_asks_at_least(road, word):
    _asks_at_least(f"echo a | {road.replace('S', word)}")


@pytest.mark.parametrize("row", ["echo a | xargs -i% sh -c 'echo %'", "echo a | xargs --replace=% sh -c 'echo %'",
                                 "echo a | xargs -IX sh -c 'echo X'"])
def test_a_string_xargs_fills_in_by_another_name_asks_at_least(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row", ["ls | xargs -I $'%' sh -c 'echo %'", "ls | xargs -I$'%' sh -c 'echo %'",
                                 "ls | xargs --replace=$'%' sh -c 'echo %'", "ls | xargs -I $'{}' sh -c 'echo {}'",
                                 "ls | xargs -I $'\\x25' sh -c 'echo %'", "ls | xargs -i$'%' sh -c 'echo %'"])
def test_a_replace_string_written_in_ansi_c_quotes_is_read_as_bash_hands_it(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row, plain", [
    ("ls | xargs -I{} cp {} /tmp/backup/", "ls | xargs -I{} cp x /tmp/backup/"),
    ("echo a | xargs -I{} sh -c 'echo \"$1\"' _ {}", "echo a | xargs sh -c 'echo \"$1\"' _"),
    ("echo a | xargs sh -c 'echo {}'", "echo a | xargs sh -c 'echo x'")])
def test_a_string_xargs_does_not_fill_in_answers_as_written_out(row, plain):
    _as_plain(row, plain)


# --- find: a clause as written beside it re-quoted, and the {} it replaces in a string a shell reads ----------

_FIND = ["find . -exec S \\;", "find . -execdir S \\;", "find . -ok S \\;", "find . -okdir S \\;",
         "find . -name 'x*' -exec S +", "find . -type f -exec env S \\;", "find . -exec timeout 5 S \\;"]


@pytest.mark.parametrize("action", _FIND)
@pytest.mark.parametrize("string", ["sh -c 'echo {}'", 'sh -c "echo {}"', "bash -c 'cat {} ; echo'"])
def test_a_string_find_fills_in_asks_at_least(action, string):
    _asks_at_least(action.replace("S", string))


@pytest.mark.parametrize("xargs", ['xargs -I "$r"', "xargs -I $r", 'xargs -I"$r"', 'xargs --replace="$r"',
                                   'env xargs -I "$r"', 'xargs -i"$r"'])
def test_a_replace_string_the_outer_shell_fills_in_behind_find_asks_at_least(xargs):
    # find hands the clause's filled word on as text: it carries the mark.
    _asks_at_least(f"r=Z; find . -maxdepth 0 -exec {xargs} sh -c 'echo hi' \\;")


def test_a_replace_string_written_out_behind_find_answers_as_today():
    _as_plain("find . -maxdepth 0 -exec xargs -I% sh -c 'echo hi' \\;", "find . -maxdepth 0 -exec xargs sh -c 'echo hi' \\;")


@pytest.mark.parametrize("action", _FIND)
def test_a_string_the_outer_shell_fills_in_behind_find_asks_at_least(action):
    _asks_at_least(_X + action.replace("S", 'sh -c "echo $x"'))


@pytest.mark.parametrize("row, plain", [
    ("find . -exec sh -c 'echo \"$1\"' _ {} \\;", "find . -exec sh -c 'echo x' _ \\;"),
    ("find . -name '*.py' -exec python3 -m py_compile {} \\;", "find . -name '*.py' -exec python3 -m py_compile x \\;"),
    ("find . -exec echo {} \\;", "find . -exec echo x \\;"), ("find . -type f -exec wc -l {} +", "find . -type f -exec wc -l x +")])
def test_a_find_clause_with_no_fill_answers_as_written_out(row, plain):
    _as_plain(row, plain)


# --- an awk program the outer shell fills in -----------------------------------------------------------------

_AWK_X = "x='}BEGIN{system(\"cat " + _T + "\")}{'; "


@pytest.mark.parametrize("awk", ["awk", "gawk", "mawk", "nawk"])
@pytest.mark.parametrize("program", ['"{print $x}"', '"BEGIN{}$x"', "'{print '\"$x\"'}'", '-e "$x"', '"NR==${n:-$x}"'])
def test_an_awk_program_the_outer_shell_fills_in_asks_at_least(awk, program):
    _asks_at_least(f"{_AWK_X}echo a | {awk} {program}")


@pytest.mark.parametrize("row, plain", [
    ("echo a | awk '{print $1}'", "echo a | awk '{print $1}'"), ("awk -F: '{print $1}' /etc/passwd", "awk -F: '{print $1}' /etc/passwd"),
    ("x=1; awk -v n=\"$x\" 'NR==n' f", "awk -v n=1 'NR==n' f"), ("awk '{print}' \"$f\"", "awk '{print}' f")])
def test_an_awk_program_only_awk_fills_in_answers_as_written_out(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row", ['awk "NR==$n" f.txt', "/bin/bash -lc 'awk \"NR==$n\" f.txt'"])
def test_an_awk_comparison_the_outer_shell_fills_in_asks_at_least(row):
    # Once a daily form at the read tier: the value of n becomes awk code.
    _asks_at_least(row)


@pytest.mark.parametrize("row", ["x='e cat " + _T + "'; echo a | sed \"1$x\"", "echo a | sed \"$x\" f"])
def test_a_sed_script_the_outer_shell_fills_in_asks_at_least(row):
    _asks_at_least(row)


# --- the shell's own variables it runs later as code --------------------------------------------------------

_LATER = ["N='$(cat T)'; :", "N='$(cat T)' bash -xc :", "export N='$(cat T)'", "declare -x N='$(cat T)'",
          "local N=f", "readonly N=f", "typeset N=f", "env N=./f bash -c :", "env -u X N=f bash -c :",
          "N+=x; :", "read N < f", "printf -v N %s f", "if true; then N=f; fi", "printf -vN %s f", "read -r -a N < f",
          "read -raN < f", "read -p x N < f"]


@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("form", _LATER)
def test_a_variable_the_shell_runs_later_asks_at_least(name, form):
    _asks_at_least(form.replace("N", name).replace("T", _T))


@pytest.mark.parametrize("name", ["PROMPT_COMMAND", "PS0", "PS1", "PS2", "PS3", "ENVIRONMENT", "MY_ENV", "ENV"])
def test_a_prompt_or_another_name_answers_as_today(name):
    _as_plain(f"{name}='echo x'; :", "X='echo x'; :")
    _as_plain(f"export {name}='echo x'", "export X='echo x'")


@pytest.mark.parametrize("row, plain", [
    ("export ENV=production", "export X=production"), ("ENV=dev echo hi", "X=dev echo hi"), ('local ENV="$1"', 'local X="$1"'),
    ("for ENV in a b; do :; done", "for X in a b; do :; done"), ("declare -x ENV=f", "declare -x X=f"),
    (": ${ENV:=f}", ": ${X:=f}")])
def test_setting_env_answers_as_today(row, plain):
    # Only an interactive shell in POSIX mode reads it: that start asks.
    _as_plain(row, plain)


@pytest.mark.parametrize("shell", ["bash", "sh", "dash", "ash", "/bin/sh"])
@pytest.mark.parametrize("form", ["S -ic 'echo hi'", "S -i -c 'echo hi'", "S -ci 'echo hi'", "S -eic 'echo hi'",
                                  "S -c -i 'echo hi'", "S -o interactive -c 'echo hi'", "env S -ic 'echo hi'",
                                  "timeout 5 S -ic 'echo hi'", "S -c 'S -ic :'", "S --posix -ic 'echo $PATH'"])
def test_a_shell_started_interactive_with_a_string_asks_at_least(shell, form):
    _asks_at_least(form.replace("S", shell))


@pytest.mark.parametrize("shell", ["sh", "bash", "dash"])
@pytest.mark.parametrize("form", ["f=-i; S $f -c 'echo hi'", "f=-i; S \"$f\" -c 'echo hi'", "f=i; S -${f}c 'echo hi'",
                                  "f=i; S -e$f -c 'echo hi'", "S ${f:-} -c 'echo hi'", "o=interactive; S -o $o -c 'echo hi'",
                                  "o=interactive; S -o \"$o\" -c 'echo hi'", "S -? -c 'echo hi'", "S $a $b -c 'echo hi'",
                                  "f=-i; env S $f -c 'echo hi'", "export ENV=workspace/f; f=-i; S $f -c :",
                                  "ls | xargs -I{} S {} -c 'echo hi'", "ls | xargs -I{} S -o {} -c 'echo hi'",
                                  "ls | xargs -I% S -e% -c 'echo hi'"])
def test_an_option_word_the_outer_shell_fills_in_may_start_a_shell_interactive(shell, form):
    _asks_at_least(form.replace("S", shell))


@pytest.mark.parametrize("shell", ["sh", "bash", "dash"])
@pytest.mark.parametrize("form", ["l=posix; S --$l -c 'echo hi'", "l='posix -i'; S --$l -c 'echo hi'",
                                  "l=posix; S \"--$l\" -c 'echo hi'", "l=x; S --posix$l -c 'echo hi'",
                                  "f='x -i'; S --rcfile $f -c 'echo hi'", "f='x -i'; S --init-file $f -c 'echo hi'",
                                  "x='extglob -i'; S -O $x -c 'echo hi'", "x='extglob -i'; S +O $x -c 'echo hi'",
                                  "f=x; S --rcfile \"$f\" -c 'echo hi'", "x=extglob; S -O \"$x\" -c 'echo hi'",
                                  "ls | xargs -I{} S --{} -c 'echo hi'", "ls | xargs -I{} S --rcfile {} -c 'echo hi'"])
def test_a_long_option_word_or_a_value_the_outer_shell_fills_in_asks_at_least(shell, form):
    # bash starts interactive from a filled long word or a value that splits
    # into ``-i``; a quoted value counts too (the word reader marks it alike).
    _asks_at_least(form.replace("S", shell))


@pytest.mark.parametrize("row", ["bash --rcfile workspace/rc -c 'echo hi'", "bash --norc -c 'echo hi'",
                                 "bash --posix -c 'echo hi'", "bash -O extglob -c 'echo hi'", "bash --login -c 'echo hi'"])
def test_a_shells_written_long_options_answer_as_today(row):
    _as_plain(row, "bash -c 'echo hi'")


@pytest.mark.parametrize("row, plain", [("bash -i +i -c 'echo hi'", "bash -c 'echo hi'"),
                                        ("sh +o interactive -c 'echo hi'", "sh -c 'echo hi'"),
                                        ("bash -c 'echo hi' -i", "bash -c 'echo hi' x"),
                                        ("bash -c 'echo hi' $f", "bash -c 'echo hi' x")])
def test_a_shell_not_started_interactive_answers_as_today(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row, plain", [("echo PS4=x", "echo X=x"), ("grep BASH_ENV= f", "grep X= f")])
def test_a_name_that_is_no_assignment_answers_as_today(row, plain):
    _as_plain(row, plain)


# --- the two last rules, behind every wrapper, a name as bash reads it ---------------------------------------

_BEHIND = ["nice", "nice -n 5", "timeout 5", "nohup", "time", "exec", "command", "stdbuf -o0", "setsid", "ionice -c3",
           "echo a | xargs", "coproc", "builtin command", "env env", "time -p", "\\command"]
_BUILTIN_BEFORE = ["command", "builtin", "command -p", "builtin command", "\\command"]


@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("wrapper", _BEHIND)
def test_a_variable_the_shell_runs_later_asks_behind_a_wrapper(name, wrapper):
    _asks_at_least(f"{wrapper} env {name}=v bash -xc :")


@pytest.mark.parametrize("value", ["'$(cat " + _T + ")' bash -xc :", "workspace/f bash -c :"])
@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("before", ["time", "time -p", "! time", "time A=1", "time -- ", "time !"])
def test_an_assignment_behind_time_answers_as_its_plain_form(name, before, value):
    # time is a keyword: the assignment is its pipeline's, as with no time.
    plain = f"{'A=1 ' if 'A=1' in before else ''}{name}={value}"
    _as_plain(f"{before} {name}={value}", plain)


@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("form", [": <<EOF\n${N:=workspace/f}\nEOF", "cat <<EOF\n${N:=workspace/f}\nEOF",
                                  "read -r x <<EOF\n${N=workspace/f}\nEOF", ": <<-EOF\n\t${N:=workspace/f}\n\tEOF",
                                  "{ cat; } <<EOF\na ${N:=workspace/f} b\nEOF"])
def test_a_default_that_assigns_in_a_here_document_line_asks_at_least(name, form):
    # The outer shell expands the line, and the default assigns there.
    _asks_at_least(f"unset {name}; " + form.replace("N", name) + "\nset -x; :")


@pytest.mark.parametrize("row, plain", [(": <<'EOF'\n${PS4:=f}\nEOF", ": <<'EOF'\nx\nEOF"),
                                        (": <<EOF\n\\${PS4:=f}\nEOF", ": <<EOF\nx\nEOF"),
                                        (": <<EOF\n${PS4:-f}\nEOF", ": <<EOF\nx\nEOF")])
def test_a_here_document_line_that_assigns_nothing_answers_as_today(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row, plain", [("time -p echo PS4=x", "echo PS4=x"), ("time cmd PS4=x", "cmd PS4=x"),
                                        ("time 'PS4=x' true", "'PS4=x' true")])
def test_a_word_behind_time_that_is_no_assignment_answers_as_today(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("before", _BUILTIN_BEFORE)
@pytest.mark.parametrize("form", ["export N=v", "declare -x N=v", "readonly N=v", "typeset -x N=v", "read -r N < f",
                                  "printf -v N %s v"])
def test_a_variable_the_shell_runs_later_asks_behind_command_or_builtin(name, before, form):
    _asks_at_least(f"{before} {form.replace('N', name)}")


@pytest.mark.parametrize("row", ['command declare "$x=1"', 'builtin export "$x=1"', 'command readonly "$x=1"',
                                 'builtin typeset "$x=1"', 'command read "$x" < f', 'builtin printf -v "$x" %s 1',
                                 'command test -v "$x"', 'builtin [ -v "$x" ]', 'time read "$x" < f',
                                 'nice env declare "$x=1"'])
def test_a_name_a_builtin_takes_asks_behind_command_builtin_or_time(row):
    _asks_at_least("x='a[$(cat " + _T + ")]'; " + row)


@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("form", ["export P'S'4=v", "declare -x P\\S4=v", "read -r P'S4' < f", 'printf -v P"S4" %s v',
                                  "env P''S4=v bash -xc :", "export 'PS4=v'", "local \\PS4=v"])
def test_a_name_written_with_a_quote_or_a_backslash_asks_at_least(name, form):
    word = {"PS4": ("P", "S4"), "BASH_ENV": ("BASH_", "ENV")}[name]
    _asks_at_least(form.replace("PS4", name).replace("P'S'4", f"{word[0]}'{word[1]}'").replace("P\\S4", f"{word[0]}\\{word[1]}")
                   .replace("P'S4'", f"{word[0]}'{word[1]}'").replace('P"S4"', f'{word[0]}"{word[1]}"')
                   .replace("P''S4", f"{word[0]}''{word[1]}"))


@pytest.mark.parametrize("name, escaped", [("PS4", "\\x50S4"), ("BASH_ENV", "\\x42ASH_ENV")])
@pytest.mark.parametrize("form", ["export $'<e>'=v", "export <h>$'<t>'=v", "printf -v $'<e>' %s v",
                                  "read -r $'<e>' < f", "declare -x $'<e>'=v", "export <h>{<t>,Y}=v",
                                  "export {<h>,Q}<t>=v", "declare -x <h>{<t>,Y}=v", "read -r <h>{<t>,Y} < f"])
def test_a_name_bash_builds_from_ansi_c_quotes_or_a_brace_group_asks_at_least(name, escaped, form):
    # The name as the word reader decodes it, as bash reads it.
    _asks_at_least(form.replace("<e>", escaped).replace("<h>", name[0]).replace("<t>", name[1:]))


@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("spelling", ["{<h>,Q}{<t>,T}", "{<h>,Q}\"<t>\"", "\"<h>\"{<t>,Y}", "{<h>,Q}'<t>'", "'<h>'{<t>,Y}",
                                      "{<h>,Q}\\<t>"])
@pytest.mark.parametrize("writer", ["export @=v", "declare -x @=v", "readonly @=v", "read -r @ < f", "printf -v @ %s v"])
def test_a_name_built_from_a_brace_group_beside_a_quote_or_a_group_asks_at_least(name, spelling, writer):
    # bash builds the name from every piece: the first look lets the decode read it.
    _asks_at_least(writer.replace("@", spelling.replace("<h>", name[0]).replace("<t>", name[1:])))


@pytest.mark.parametrize("line, seconds", [
    (": <<EOF\n" + "${PS4:=a} " * 6100 + "\nEOF", 0.3), (": <<EOF\n" + "${PS4:=a}\n" * 6100 + "EOF", 0.3)])
def test_a_default_that_assigns_many_times_in_a_body_is_judged_once(line, seconds):
    # 61 KB of one default in a here-document, on a line and a line each:
    # about four times the tree before the rule, which lifts it once.
    started = thread_cpu()
    d = path_shell._check_bash(line, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(seconds), len(line)
    assert d.allowed and d.permission_tier == "ask", d


@pytest.mark.parametrize("row, plain", [("export {X,Y}=v", "export X=v"), ("echo P{S4,Y}=v", "echo PS4=v"),
                                        ("echo $'PS4=v'", "echo PS4=v"), ("export $'X'=v", "export X=v")])
def test_a_built_word_that_sets_no_such_name_answers_as_today(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row, plain", [("P'S'4=v; :", "X'Y'Z=v; :"), ("'PS4=v' true", "'XYZ=v' true")])
def test_a_quoted_name_before_a_command_is_no_assignment(row, plain):
    # bash reads an assignment's name bare only: these are command words.
    _as_plain(row, plain)


@pytest.mark.parametrize("name", ["PS4", "BASH_ENV"])
@pytest.mark.parametrize("form", ["mapfile -t N < f", "readarray -t N < f", "wait -n -p N", "for N in v; do :; done",
                                  "select N in v; do :; done", "for N; do :; done", ": ${N:=v}", ': "${N=v}"',
                                  'echo "${x:-${N:=v}}"', "cat <<< ${N:=v}", "command mapfile -t N < f"])
def test_every_form_of_the_claim_sets_a_variable_the_shell_runs_later(name, form):
    _asks_at_least(form.replace("N", name))


@pytest.mark.parametrize("row", ["export BASH_ENV", "declare -x BASH_ENV", "readonly BASH_ENV", "nice export BASH_ENV"])
def test_bash_env_with_no_value_asks_at_least(row):
    # A value set any other way (let, a number) then names the file bash reads.
    _asks_at_least(row)


@pytest.mark.parametrize("row, plain", [
    ("export PS4", "export X"), ('for x in "$PS4"; do :; done', 'for x in "$Y"; do :; done'),
    ('mapfile "$x" < f', "mapfile y < f"), ("echo '${PS4:=v}'", "echo 'v'"), (": ${PS4:-v}", ": ${Y:-v}"),
])
def test_a_form_outside_the_claim_answers_as_today(row, plain):
    _as_plain(row, plain)


# --- a value the shell reads again: a prompt expansion, a name a builtin takes ---------------------------------

_AGAIN = ['echo "${x@P}"', "echo ${x@P}", 'y="${x@P}"', 'printf -v "$x" %s 1', "read \"$x\" <<< 1",
          'read -r "$x" < f', 'declare "$x=1"', 'local "$x"=1', 'export "$x=1"', 'readonly "$x=1"', 'typeset "$x"=1',
          "[[ -v $x ]]", 'test -v "$x"', '[ -v "$x" ]', 'if [[ -v $x ]]; then :; fi', 'printf -v"$x" %s 1',
          'read -a "$x" < f', 'read -ra "$x" < f', 'read -p p "$x" < f', 'read -t 5 -r "$x" < f', 'wait -n -p "$x"',
          'wait -p"$x"']


@pytest.mark.parametrize("row", _AGAIN)
def test_a_value_the_shell_reads_again_asks_at_least(row):
    _asks_at_least("x='a[$(cat " + _T + ")]'; " + row)


@pytest.mark.parametrize("row, plain", [
    ("echo '${x@P}'", "echo 'x'"), ('printf -v name %s "$x"', "printf -v name %s x"), ('read -r line < f', "read -r line < f"),
    ('export PATH="$HOME/bin:$PATH"', 'export PATH="x"'), ('local i="$v"', "local i=x"), ("[[ -v name ]]", "[[ -v name ]]"),
    ('declare -A map', 'declare -A map'), ("export $n", "export n"), ('declare -f "$fn"', "declare -f fn"),
    ("typeset -F $name", "typeset -F name")])
def test_a_name_written_out_answers_as_today(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row, plain", [
    ('read -p "$prompt" answer', "read -p prompt answer"), ('read -t "$timeout" -r line', "read -t 5 -r line"),
    ('read -r -u "$fd" line', "read -r -u 3 line"), ('read -d "$delim" -r x', "read -d : -r x"),
    ('read -n "$n" -r x', "read -n 1 -r x"), ('read -N "$n" x', "read -N 1 x"), ('read -e -i "$text" x', "read -e -i t x"),
    ('while read -r -t "$t" line; do echo "$line"; done < f', 'while read -r -t 5 line; do echo "$line"; done < f'),
    ('printf \'%s\\n\' -v "$x"', "printf '%s\\n' -v x"), ('read -rp "$msg" ok', "read -rp msg ok"),
])
def test_an_options_value_is_no_name(row, plain):
    # read's prompt, time, descriptor, delimiter, count and text, and a -v
    # that printf prints: bash evaluates none of them.
    _as_plain(row, plain)


# --- a shell's -c string: its first operand ----------------------------------------------------------------

@pytest.mark.parametrize("row, plain", [
    ('bash script.sh -c "echo $x"', "bash script.sh -c 'echo x'"), ('bash script.sh -xc "echo $x"', "bash script.sh -xc y"),
    ('sh ./run.sh -c "$x"', "sh ./run.sh -c y"), ('bash -- f -c "$x"', "bash -- f -c y"),
])
def test_a_c_after_a_scripts_name_is_the_scripts_word(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("shell", ["bash", "sh", "dash"])
@pytest.mark.parametrize("options", ["-c -x", "-c --", "-ceo pipefail", "-c -o pipefail", "-c +x", "-c -e", "-c -x --"])
@pytest.mark.parametrize("string", ["'echo hi'", "'cat " + _T + "'", "'rm -f " + _T + "'", "'echo hi' x -i"])
def test_a_string_after_c_and_an_option_answers_as_its_plain_form(shell, options, string):
    # The shell reads its options, then its string, and runs the string: the
    # older reading took the option for the string and never read it.
    _as_plain(f"{shell} {options} {string}", f"{shell} -c {string}")


@pytest.mark.parametrize("row, plain", [
    ('sh -c "cat $f ' + _T + '"', "sh -c 'cat " + _T + "'"), ('sudo sh -c "echo $line >> ' + _T + '"', "sudo sh -c 'echo x >> " + _T + "'"),
    ('bash -c "cat $f | wc -l"', "bash -c 'cat f | wc -l'"),
    ('bash "$x" -c "rm -f ' + _T + '"', 'bash -c "rm -f ' + _T + '"'), ("bash $opts -c 'cat " + _T + "'", "bash -c 'cat " + _T + "'"),
    ('bash "${x:-y}" -c \'cat ' + _T + "'", "bash -c 'cat " + _T + "'")])
def test_a_word_the_outer_shell_fills_in_before_c_may_be_an_option(row, plain):
    # x=-e makes bash "$x" -c 'rm …' run rm: the string is still read, and a
    # filled string after -c is the string. Never more allowed than written out.
    for name, ctx in _matrix().items():
        d, p = path_shell._check_bash(row, ctx), path_shell._check_bash(plain, ctx)
        assert d.allowed <= p.allowed, (name, row, d, p)


@pytest.mark.parametrize("row", ['bash -o pipefail -c "echo $x"', 'bash -O extglob -c "echo $x"', 'bash +o posix -c "echo $x"',
                                 'bash -eo pipefail -c "echo $x"', 'bash --rcfile f -c "echo $x"', 'bash -c -x "echo $x"',
                                 'bash -xc "echo $x"', 'bash --norc -c "echo $x"'])
def test_a_c_string_past_the_shells_other_options_asks_at_least(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row", ['cat <<< "${x@P}"', "cat <<< ${x@P}", 'echo a | cat <<< "${x@P}"', ': > "${x@P}"',
                                 'echo a >> "${x@P}"', 'cat < "${x@P}"', 'echo a &> "${x@P}"', 'echo a 2> "${x@P}"',
                                 'exec 3> "${x@P}"', "cat <<EOF\n${x@P}\nEOF", "cat <<-EOF\n\t${x@P}\nEOF",
                                 "cat <<EOF\nsome text ${x@P} more\nEOF", "cat <<EOF\n'${x@P}'\nEOF"])
def test_a_prompt_expansion_asks_wherever_bash_expands_it(row):
    _asks_at_least("x='$(cat " + _T + ")'; " + row)


@pytest.mark.parametrize("row, plain", [
    ("cat <<'EOF'\n${x@P}\nEOF", "cat <<'EOF'\ny\nEOF"), ('cat <<"EOF"\n${x@P}\nEOF', 'cat <<"EOF"\ny\nEOF'),
    ("cat <<EOF\n\\${x@P}\nEOF", "cat <<EOF\ny\nEOF"), ("cat <<< '${x@P}'", "cat <<< 'y'"), ("echo \\${x@P}", "echo y"),
])
def test_a_prompt_expansion_bash_does_not_expand_answers_as_today(row, plain):
    _as_plain(row, plain)


# --- the inner shell's own: as today --------------------------------------------------------------------------

@pytest.mark.parametrize("row, plain", [
    ("x=1; bash -c 'echo $x'", "bash -c 'echo 1'"), ('x=1; bash -c "echo \\$x"', "bash -c 'echo 1'"),
    ('bash -c "echo $?"', "bash -c 'echo 0'"), ('bash -c "echo $# $$ $! $-"', "bash -c 'echo 0'"),
    ('bash -c "echo ${#x} ${#} ${#@}"', "bash -c 'echo 0'"), ("x=1; bash -c 'echo \"$1\"' _ \"$x\"", "bash -c 'echo 1'"),
    ("eval 'echo $x'", "eval 'echo x'"), ('bash -c "echo a~b"', "bash -c 'echo a~b'"), ('bash -c "[a]"', "bash -c '[a]'"),
    ("alias ll='ls -la'", "alias ll='ls -la'"), ("bash -c 'cd \"$1\" && make' _ \"$dir\"", "bash -c 'cd x && make'"),
])
def test_a_string_only_the_inner_shell_fills_in_answers_as_written_out(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row", [
    "find . -exec sh -c echo\\ x* \\;", "find . -exec sh -c \"echo \"x* \\;", "find . -exec sh -c echo\\ x? \\;",
    "find . -exec sh -c echo\\ [ab] \\;", "find . -exec sh -c ~/bin/run \\;", "find . -exec env sh -c echo\\ x* \\;",
])
def test_a_find_clause_keeps_the_glob_tilde_and_brace_the_outer_shell_reads(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row", ['awk -e"{print $x}" f', 'awk --source="{print $x}" f', 'awk -W source="{print $x}" f',
                                 'gawk -e"BEGIN{}$x" f', 'awk --source="NR==$n" f'])
def test_an_awk_program_by_a_fused_option_the_outer_shell_fills_in_asks_at_least(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row, plain", [
    ("awk -e'{print $1}' f", "awk -e '{print $1}' f"), ("awk --source='{print $1}' f", "awk --source '{print $1}' f"),
    ("find . -exec sh -c 'echo x*' \\;", "find . -exec sh -c 'echo y' \\;"),
])
def test_a_fused_or_quoted_program_written_out_answers_as_today(row, plain):
    _as_plain(row, plain)


# --- a placeholder, carried by the one walk -----------------------------------------------------------------

@pytest.mark.parametrize("row", [
    "find . -exec awk 'BEGIN{print \"{}\"}' \\;", "find . -exec awk -e '/{}/' \\;", "echo a | xargs -I{} awk '/{}/{print}' f",
    "echo a | xargs -I% find . -exec sh -c 'echo %' \\;", "echo a | xargs -I% env timeout 5 find . -exec sh -c 'echo %' \\;",
    "find . -exec xargs -I% sh -c 'echo {}' \\;", "echo a | xargs -I% xargs -I@ sh -c 'echo %'",
])
def test_a_placeholder_reaches_every_command_below_its_program(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row, plain", [
    ("find . -exec awk 'BEGIN{print 1}' \\;", "find . -exec awk 'BEGIN{print 1}' \\;"),
    ("echo a | xargs -I% sh -c 'echo x' _ %", "echo a | xargs -I% sh -c 'echo x' _ b"),
    ("echo a | xargs -I% awk '/x/{print}' %", "echo a | xargs -I% awk '/x/{print}' f"),
])
def test_a_placeholder_outside_the_handed_string_answers_as_written_out(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("levels, seconds", [(8, 1), (18, 1)])
def test_a_chain_of_xargs_is_refused_in_bounded_time(levels, seconds):
    # One walk, one depth: each xargs is a level of the check's nesting.
    # A raise would let the line run under Codex, whose hook fails open.
    line = "echo a | " + "xargs -I{} " * levels + "sh -c 'echo x'"
    for name, ctx in _matrix().items():
        started = thread_cpu()
        d = path_shell._check_bash(line, ctx)
        assert thread_cpu() - started < cpu_bound(seconds), (name, levels)
        assert not d.allowed, (name, levels, d)


# --- rows of the reader's list and of B5 -----------------------------------------------------------------------

@pytest.mark.parametrize("row", [
    'coproc sh -c "echo $x"', 'coproc dash -c "echo $x"', 'coproc eval "echo $x"',
    "bash -c 'trap \"$1\" EXIT' _ \"$x\"", "bash -c 'alias a=\"$1\"' _ \"$x\"",
])
def test_a_road_behind_coproc_or_inside_a_string_asks_at_least(row):
    _asks_at_least(_X + row)


@pytest.mark.parametrize("row", [
    "echo a | xargs -I{} sh -c {}", "echo a | xargs -i sh -c {}", "find . -exec sh -c {} \;", "find . -execdir sh -c {} \;",
    "find . -ok sh -c {} \;", "find . -okdir sh -c {} \;", "printf 'echo x' | xargs -0 sh -c", '"$sh" -c "echo x"',
    "$sh -c 'echo x'", "e=eval; $e 'echo x'", "env 'BASH_FUNC_x%%=() { cat " + _T + "; }' bash -c x", "bash",
])
def test_a_guard_that_asks_today_still_asks(row):
    _asks_at_least(row)


@pytest.mark.parametrize("row, plain", [
    ("git submodule foreach 'echo $name'", "git submodule foreach 'echo name'"), ('ssh host "ls $x"', "ssh host 'ls x'"),
    ('ssh host "cat $x"', "ssh host 'cat x'"), ("alias '[[=ls'", "alias 'll=ls'"), ("bash -c {echo,x}", "bash -c echo x"),
])
def test_a_guard_answers_as_today(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row", ['trap -- "$x" EXIT', 'mapfile -t -C"$x" arr < f', 'readarray -C "$x" -c 1 arr < f'])
def test_a_kept_command_is_found_by_its_place_and_asks_at_least(row):
    _asks_at_least(_X + row)


@pytest.mark.parametrize("row, plain", [
    ("trap 'echo a' \"$sig\" EXIT", "trap 'echo a' INT EXIT"), ('bash -c "echo ${#arr[*]}"', "bash -c 'echo 0'"),
    ('bash -c "echo ${#arr[@]}"', "bash -c 'echo 0'"), ('mapfile -t -C "echo" -c "$n" arr < f', 'mapfile -t -C echo -c 1 arr < f'),
])
def test_a_signal_a_count_and_an_option_value_answer_as_written_out(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("row", [
    "mapfile -d 'echo $x' -C \"echo $x\" -c 1 arr < workspace/f", "readarray -d 'echo $x' -C \"echo $x\" -c 1 arr < workspace/f",
    "r=%; echo x | xargs -I \"$r\" sh -c 'echo %'", "r=%; echo x | xargs -I\"$r\" sh -c 'echo %'",
    "r=%; echo x | xargs --replace=\"$r\" sh -c 'echo %'", "r=%; echo x | xargs -i\"$r\" sh -c 'echo %'",
    "r=%; echo x | xargs -I \"$r\" awk 'BEGIN{print 1}'", "echo a | xargs -I{} awk '{}'", 'echo a | xargs -I{} awk "{}"',
    "echo a | xargs -I% awk 'BEGIN{print %}'", "echo a | xargs -I{} env awk '{}'", "echo a | xargs -i awk 'BEGIN{print {}}'",
    "find . -name 'x*' -exec awk 'BEGIN{print \"{}\"}' \;", "find . -name '*.awkp' -exec awk '{}' \;",
    "echo x | xargs -I% find . -maxdepth 0 -exec sh -c 'echo %' \;",
])
def test_the_reader_s_rows_on_named_roads_ask_at_least(row):
    _asks_at_least(_X + row)


@pytest.mark.parametrize("row, plain", [
    ("r=%; echo x | xargs -I \"$r\" echo %", "r=%; echo x | xargs -I % echo %"),
    ("find . -exec wc -l {} +", "find . -exec wc -l x +"), ("find . -name '*.py' -exec python3 -m py_compile {} \;",
                                                            "find . -name '*.py' -exec python3 -m py_compile x \;"),
])
def test_a_placeholder_no_second_evaluation_reads_answers_as_written_out(row, plain):
    _as_plain(row, plain)


@pytest.mark.parametrize("folder", ["/knowledge/notes", "/workspace/notes", "workspace"])
def test_a_find_that_edits_the_files_it_finds_answers_as_today(folder):
    # find's {} is the file it hands on, never a file of the working folder:
    # the line is allowed wherever an edit of a file in the folder is.
    row, plain = f"find {folder} -name '*.md' -exec sed -i 's/a/b/' {{}} \\;", f"sed -i 's/a/b/' {folder}/x.md"
    for name, ctx in _matrix().items():
        d, p = path_shell._check_bash(row, ctx), path_shell._check_bash(plain, ctx)
        assert d.allowed >= p.allowed, (name, row, d, p)


# --- cost: the words of a long string read once more -------------------------------------------------------

@pytest.mark.parametrize("line, seconds", [
    ("alias " + 'a="$x" ' * 6000, 1.6),
    ("find . " + "-exec sh -c 'echo {}' \\; " * 1000, 1.7), ("find . " + '-exec sh -c "echo $x" \\; ' * 1000, 2.2)])
def test_a_long_string_the_outer_shell_fills_in_costs_one_more_read(line, seconds):
    started = thread_cpu()
    path_shell._check_bash(line, _matrix()["editor"])
    took = thread_cpu() - started
    assert took < cpu_bound(seconds), len(line)


@pytest.mark.parametrize("line, seconds", [
    ("echo a | " + "xargs -I{} " * 8 + "echo " + "{} " * 5300, 3.4),
])
def test_a_nested_find_or_xargs_is_walked_once(line, seconds):
    # Each bound is about twice a first read of the line in a fresh process.
    started = thread_cpu()
    d = path_shell._check_bash(line, _matrix()["editor"])
    assert thread_cpu() - started < cpu_bound(seconds), len(line)
    assert d.allowed and d.permission_tier in ("ask", "read"), d


# The rows whose lines the check of a supported release does not read in a
# straight line: the command check's private kit holds each line with its
# seconds and its answer (tests/auth/test_check_time.py ``floor_check``), and
# each row skips without the kit.
@pytest.mark.parametrize("index", range(15))
def test_a_line_the_private_kit_holds_answers_in_its_time(index):
    from tests.auth.test_check_time import floor_check
    floor_check("test_floor_strings", index, 15)

"""The scripts a person runs on a server host run under bash 3.2, the bash of a
Mac with Docker Desktop. A rule below names each construct a later bash
brought; none may appear in the five scripts. The programs the scripts carry
for Python (their here-documents) are not shell and are not read.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
SCRIPTS = ("install.sh", "compose.sh", "upgrade.sh", "backup.sh", "restore.sh")

_NAME = r"[A-Za-z_][A-Za-z_0-9]*"

# (what it is, the pattern that finds it, an example it must find)
RULES = (
    ("an associative array (bash 4.0)", r"\b(?:local|declare|typeset)\s+-[a-zA-Z]*A", "local -A seen=()"),
    ("a name reference (bash 4.3)", r"\b(?:local|declare|typeset)\s+-[a-zA-Z]*n\b", "local -n ref=x"),
    ("declare -g (bash 4.2)", r"\bdeclare\s+-[a-zA-Z]*g", "declare -g X=1"),
    ("mapfile or readarray (bash 4.0)", r"\b(?:mapfile|readarray)\b", "mapfile -t lines < f"),
    ("a case change in an expansion (bash 4.0)", rf"\$\{{{_NAME}(?:\[[^]]*\])?(?:\^\^?|,,?)\}}", 'v="${x,,}"'),
    ("a transformation of an expansion (bash 4.4)", rf"\$\{{{_NAME}(?:\[[^]]*\])?@[QEPAKa]\}}", 'echo "${x@Q}"'),
    ("a negative array index (bash 4.3)", rf"\$\{{{_NAME}\[-[0-9]+\]\}}", 'echo "${a[-1]}"'),
    ("a fraction of a second for read -t (bash 4.0)", r"\bread\b[^\n;|&]*-[a-zA-Z]*t\s*\"?[0-9]*\.[0-9]",
     "read -rt 0.1 x"),
    ("coproc (bash 4.0)", r"\bcoproc\b", "coproc cat"),
    ("&>> or |& (bash 4.0)", r"&>>|\|&", "cmd |& tee x"),
    ("a case that falls through (bash 4.0)", r";;&|;&", "a) echo ;;&"),
    ("[[ -v ]] or test -v (bash 4.2)", r"\[\[\s+-v\s|\btest\s+-v\s|\[\s+-v\s", "[[ -v HOME ]]"),
    ("wait -n (bash 4.3)", r"\bwait\s+-n\b", "wait -n"),
    ("a variable a later bash sets", r"\$\{?(?:BASHPID|EPOCHSECONDS|EPOCHREALTIME)\b", "echo $BASHPID"),
    ("a descriptor the shell picks (bash 4.1)", rf"\{{{_NAME}\}}[<>]", "exec {fd}>file"),
    ("globstar or lastpipe (bash 4.0, 4.2)", r"shopt\s+-s\s+(?:globstar|lastpipe)", "shopt -s globstar"),
    ("printf's %(...)T (bash 4.2)", r"%\([^)]*\)T", "printf '%(%F)T'"),
    # Before bash 4.4 an empty array's elements are an unset variable under set -u:
    # each is written ${a[@]+"${a[@]}"} (or ${a[*]+${a[*]}}).
    ("an array's elements without the guard for an empty one",
     rf'(?<!\[@\]\+)"\$\{{{_NAME}\[@\]\}}"|(?<!\[\*\]\+)\$\{{{_NAME}\[\*\]\}}', 'for x in "${a[@]}"; do :; done'),
    # bash 3.2 cannot parse a bracket group written in place after =~.
    ("a regular expression with a group written after =~", r"=~\s+[^$\s][^\s]*[(|]", '[[ $x =~ ^a(b)$ ]]'),
)


def _shell_lines(path: Path) -> list[tuple[int, str]]:
    """The script's lines that are shell: no whole-line comment, no line of a
    here-document."""
    out, end = [], None
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        if line.lstrip().startswith("#"):
            continue
        m = re.search(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z_0-9]*)\1", line)
        if m and "<<<" not in line:
            end = m.group(2)
        out.append((n, line))
    return out


def _paste_without_a_file(line: str) -> bool:
    """BSD paste reads no standard input unless it is named, as `-`."""
    for m in re.finditer(r"\bpaste\b([^|;&)\n]*)", line):
        try:
            words = shlex.split(m.group(1).split("<<<")[0])
        except ValueError:
            return True
        operands, skip = [], False
        for w in words:
            if skip:
                skip = False
            elif w == "-d":
                skip = True
            elif w == "-" or not w.startswith("-"):
                operands.append(w)
        if not operands:
            return True
    return False


@pytest.mark.parametrize("what, pattern, example", RULES, ids=[r[0] for r in RULES])
def test_each_rule_finds_its_own_example(what, pattern, example):
    assert re.search(pattern, example), what


def test_paste_with_no_file_is_found_and_with_one_is_not():
    assert _paste_without_a_file("x | paste -sd' '")
    assert not _paste_without_a_file("x | paste -sd' ' -")
    assert not _paste_without_a_file("paste -s -d ' ' list.txt")


@pytest.mark.parametrize("script", SCRIPTS)
def test_a_script_run_on_a_server_host_uses_nothing_bash_3_2_lacks(script):
    found = []
    for n, line in _shell_lines(SCRIPTS_DIR / script):
        for what, pattern, _example in RULES:
            if re.search(pattern, line):
                found.append(f"{script}:{n}: {what}: {line.strip()}")
        if _paste_without_a_file(line):
            found.append(f"{script}:{n}: paste reads no file: {line.strip()}")
    assert found == []


@pytest.mark.parametrize("script", SCRIPTS)
def test_a_script_run_on_a_server_host_edits_no_file_with_sed_i(script):
    """A Mac's sed takes -i with a suffix of its own and GNU sed without one: no
    spelling serves both, so a file is written anew and moved into place."""
    found = [f"{script}:{n}: {line.strip()}" for n, line in _shell_lines(SCRIPTS_DIR / script)
             if re.search(r"\bsed\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*i", line)]
    assert found == []


# A grep that ends at its first match, read from a pipe: under pipefail the writer before it can be
# killed by SIGPIPE when grep has already ended, and the whole pipe reads as false.
EARLY_READER = r"(?<!\|)\|\s*grep\s+(?:-[A-Za-z]*q|--quiet)"


def test_the_early_reader_rule_finds_its_example():
    assert re.search(EARLY_READER, "printf '%s\\n' a b | grep -q '^a'")
    assert not re.search(EARLY_READER, "[ -n \"$x\" ] || grep -q a <<< \"$x\"")


@pytest.mark.parametrize("script", SCRIPTS)
def test_no_grep_that_ends_early_reads_a_pipe(script):
    """A loaded host refused a backup this way: printf wrote its rows a line
    at a time, grep -q matched the first and ended, the next write met no
    reader, and pipefail made "the agents tree is there" false. A grep that
    ends early reads a here-string or a file."""
    found = [line for line in (SCRIPTS_DIR / script).read_text().splitlines()
             if not line.lstrip().startswith("#") and re.search(EARLY_READER, line)]
    assert not found, found

"""The installers' downloads (scripts/install-baseline-tools.sh and .ps1,
satellite/install.sh): each file they fetch and then run or install is
checked by the SHA-256 VERSIONS.md names for its version, and a Windows
person without admin rights is told what the baseline skipped. The shell
functions run with fakes first on PATH, as test_ops_scripts.py runs them;
the PowerShell side is read as text."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess

import pytest

from tests.deploy.test_ops_scripts import REPO, SCRIPTS, _baseline_function

_BASELINE_SH = SCRIPTS / "install-baseline-tools.sh"


def _bun_zip(version="1.4.4") -> bytes:
    """A stand-in release zip: a bun for each x64 build that prints its version."""
    import io
    import zipfile
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for arch in ("x64", "x64-baseline"):
            info = zipfile.ZipInfo(f"bun-linux-{arch}/bun")
            info.external_attr = 0o755 << 16
            z.writestr(info, f"#!/bin/sh\necho {version}\n")
    return out.getvalue()


def _bun(tmp_path, mode, *, row=None, curl_fail=False):
    """install_bun from the real installer with its check, a fake curl that
    serves the stand-in zip, a fake sudo that puts an installed bun on the
    PATH, and nothing else of the host but the tools it runs."""
    fakes, tools = tmp_path / "bunbin", tmp_path / "buntools"
    for d in (fakes, tools):
        d.mkdir()
    (tmp_path / "bun.zip").write_bytes(_bun_zip())
    bodies = {
        "curl": ('#!/bin/sh\necho "curl $*" >> "$FAKE_CALLS"\n[ -n "${FAKE_CURL_FAIL:-}" ] && exit 22\n'
                 'prev=""; for a; do [ "$prev" = -o ] && out="$a"; prev="$a"; done\ncp "$FAKE_ZIP" "$out"\n'),
        "sudo": ('#!/bin/sh\necho "sudo $*" >> "$FAKE_CALLS"\n'
                 '[ "$1" = install ] && [ "$5" = /usr/local/bin/bun ] && cp "$4" "$FAKEBIN/bun" && chmod +x "$FAKEBIN/bun"\n'
                 'exit 0\n'),
        "uname": "#!/bin/sh\necho x86_64\n",
    }
    for name, body in bodies.items():
        (fakes / name).write_text(body)
        (fakes / name).chmod(0o755)
    for name in ("bash", "cat", "chmod", "cp", "grep", "mkdir", "mktemp", "python3", "rm", "sha256sum"):
        (tools / name).symlink_to(shutil.which(name))
    calls = tmp_path / "bun.log"
    calls.touch()
    sha = row or "1.4.4:" + hashlib.sha256((tmp_path / "bun.zip").read_bytes()).hexdigest()
    script = ('set -euo pipefail\n'
              'info() { echo "[INFO] $*"; }; ok() { echo "[OK] $*"; }\n'
              'warn() { echo "[WARN] $*"; }; err() { echo "[ERROR] $*" >&2; }\n'
              f'SUDO=sudo\nOTODOCK_PASST_BUILD={mode}\n'
              + "".join(_baseline_function(n) for n in ("install_bun", "_download_matches")) + "install_bun\n")
    env = {"PATH": f"{fakes}:{tools}", "FAKE_CALLS": str(calls), "FAKEBIN": str(fakes),
           "FAKE_ZIP": str(tmp_path / "bun.zip"), "TMPDIR": str(tmp_path),
           "BUN_SHA256_LINUX_X64": sha, "BUN_SHA256_LINUX_X64_BASELINE": sha,
           **({"FAKE_CURL_FAIL": "1"} if curl_fail else {})}
    r = subprocess.run([str(tools / "bash"), "-c", script], env=env, cwd=tmp_path,
                       capture_output=True, text=True, timeout=60)
    return r, calls.read_text().splitlines()


_NOT_THE_FILE = ("[ERROR] The download of Bun is not the file this version of OtoDock expects, so it was not "
                 "installed. Run this command again. If it says this again, OtoDock needs an update.")


@pytest.mark.parametrize("mode", ["auto", "required"])
def test_a_bun_download_that_is_the_pin_is_installed(tmp_path, mode):
    r, calls = _bun(tmp_path, mode)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[OK] bun 1.4.4 installed" in r.stdout
    assert any(c.startswith("sudo install -m 0755 ") and c.endswith(" /usr/local/bin/bun") for c in calls)


@pytest.mark.parametrize("row", ["1.4.4:" + "0" * 64, "1.4.3:{sha}"])
@pytest.mark.parametrize("mode", ["auto", "required"])
def test_a_bun_download_that_is_not_the_pin_is_not_installed(tmp_path, mode, row):
    """Another file, or a hash row of another version: one sentence, nothing
    installed, and in the image's build the build stops."""
    sha = hashlib.sha256(_bun_zip()).hexdigest()
    r, calls = _bun(tmp_path, mode, row=row.format(sha=sha))
    assert r.returncode == (1 if mode == "required" else 0), r.stdout + r.stderr
    assert r.stderr.strip().splitlines() == [_NOT_THE_FILE]
    assert not [c for c in calls if c.startswith("sudo")], calls


def test_a_failed_bun_download_stops_the_images_build(tmp_path):
    r, calls = _bun(tmp_path, "required", curl_fail=True)
    assert r.returncode == 1 and "[WARN] bun download failed" in r.stdout
    assert not [c for c in calls if c.startswith("sudo")], calls


_APT_KEYS = {"https://cli.github.com/packages/githubcli-archive-keyring.gpg",
             "https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key"}
_HERE_STRING = re.compile(r"@(['\"])[ \t]*\r?\n")


def _blank(s: str) -> str:
    return re.sub(r"[^\n]", " ", s)


def _quoted(t: str, i: int, out: list[str], quote: str | None, escape: str) -> int:
    """A string's text from i blanked up to its closing quote (None: to the
    end), a $(…) in it kept as code."""
    while i < len(t):
        if t[i] == escape or (quote == '"' and escape == "`" and t.startswith('""', i)):
            out.append(_blank(t[i:i + 2]))
            i += 2
        elif quote and t[i] == quote:
            out.append(quote)
            return i + 1
        elif t.startswith("$(", i):
            out.append("$(")
            i = _code(t, i + 2, out, escape, close=True)
        else:
            out.append(_blank(t[i]))
            i += 1
    return i


def _code(t: str, i: int, out: list[str], escape: str, close: bool = False) -> int:
    """Shell (escape \\) or PowerShell (escape `) code from i, up to the ) that
    closes its $( when `close`, with comments and the text of strings blanked."""
    depth = 0
    while i < len(t):
        c = t[i]
        here = _HERE_STRING.match(t, i) if escape == "`" else None
        if c == escape:
            out.append(t[i:i + 2])
            i += 2
            continue
        if close and c == ")" and depth == 0:
            out.append(c)
            return i + 1
        if close and c in "()":
            depth += 1 if c == "(" else -1
        if escape == "`" and t.startswith("<#", i):
            j = t.find("#>", i)
            j = len(t) if j < 0 else j + 2
        elif c == "#" and (escape == "`" or i == 0 or t[i - 1] in " \t\n;"):
            j = t.find("\n", i)
            j = len(t) if j < 0 else j
        elif here:
            end = t.find("\n" + here[1] + "@", i)
            end = len(t) - 2 if end < 0 else end + 1
            body: list[str] = []
            _quoted(t[i + 2:end], 0, body, None, escape)
            out.append(t[i:i + 2] + ("".join(body) if here[1] == '"' else _blank(t[i + 2:end])) + t[end:end + 2])
            i = end + 2
            continue
        elif c == "'":
            j = i + 1
            while j < len(t) and not (t[j] == "'" and (escape == "\\" or t[j + 1:j + 2] != "'")):
                j += 2 if t[j] == "'" else 1
            out.append("'" + _blank(t[i + 1:j]) + t[j:j + 1])
            i = j + 1
            continue
        elif c == '"':
            out.append(c)
            i = _quoted(t, i + 1, out, '"', escape)
            continue
        else:
            out.append(c)
            i += 1
            continue
        out.append(_blank(t[i:j]))
        i = j
    return i


def _code_of(text: str, escape: str) -> str:
    """The script as code, in place (lines and columns kept): comments and
    the text of strings, here-strings and heredocs blanked, a $(…) inside
    them kept as code."""
    if escape == "\\":
        def heredoc(m: re.Match[str]) -> str:
            body: list[str] = []
            _quoted(m[4], 0, body, None, escape)
            return m[1] + (_blank(m[4]) if m[2] else "".join(body)) + m[5]
        text = re.sub(r"(<<-?[ \t]*(['\"]?)(\w+)\2[^\n]*\n)(.*?\n)([ \t]*\3\n)", heredoc, text, flags=re.S)
    out: list[str] = []
    _code(text, 0, out, escape)
    return "".join(out)


def _command_at(text: str, pos: int, escape: str) -> str:
    """The command from pos to its line's end, its continuation lines joined."""
    lines = text[pos:].split("\n")
    cmd = lines[0]
    for line in lines[1:]:
        if not cmd.endswith(escape):
            break
        cmd = cmd[:-1] + " " + line.strip()
    return cmd


def test_the_scans_read_code_as_code():
    """What the two scans below read as code: a $(…) inside a string or a
    heredoc is code, the text around it is not, and positions are kept."""
    sh = 'x="$(curl a) curl"  # curl\ncat <<EOF\ncurl $(curl b)\nEOF\ncat <<\'X\'\n$(curl c)\nX\necho \'curl\'\n'
    code = _code_of(sh, "\\")
    assert len(code) == len(sh) and len(re.findall(r"\bcurl\b", code)) == 2
    ps = ('$a = "iwr `"$(iwr x)`" irm"  # iwr\n<# irm\n#>\n$b = @"\n$(irm y) iwr\n"@\n'
          "$c = @'\n$(iwr z)\n'@\n'it''s iwr' + \"\"\"iwr\"\"\"\n")
    code = _code_of(ps, "`")
    assert len(code) == len(ps) and re.findall(r"\b(iwr|irm)\b", code) == ["iwr", "irm"]


def test_no_installer_runs_a_download_it_did_not_check():
    """Every curl and wget in the shell installers' code: a curl writes a
    file whose first use is its check by SHA-256 (`_download_matches`) in
    the same function, a wget fetches one of the two apt keys into apt's
    keyring, outside the rule (VERSIONS.md), or the word is a package apt
    installs. No download is piped into a shell."""
    fetched, keys = set(), set()
    for path in (_BASELINE_SH, REPO / "satellite" / "install.sh"):
        text = path.read_text()
        code = _code_of(text, "\\")
        assert not re.search(r"(curl|wget)\b[^\n]*\|\s*(sudo\s+)?(ba)?sh\b", code)
        functions = list(re.finditer(r"^\w+\(\) \{\n.*?^\}\n", text, re.S | re.M))
        for m in re.finditer(r"\b(curl|wget)\b", code):
            line = text.rfind("\n", 0, m.start()) + 1
            while text[:line - 1].endswith("\\"):
                line = text.rfind("\n", 0, line - 1) + 1
            _, apt, packages = text[line:m.start()].partition("apt-get install")
            if apt and re.fullmatch(r"[\w.+@ \t\\\n-]*", packages):
                continue
            cmd = _command_at(text, m.start(), "\\")
            if m[1] == "wget":
                got = re.fullmatch(r"wget -qO- (\S+) +\| \$SUDO (tee|gpg --dearmor) .*", cmd)
                assert got and got[1] in _APT_KEYS, cmd
                keys.add(got[1])
                continue
            got = re.match(r'curl\b.*? -o "([^"]+)"', cmd)
            function = next((f for f in functions if f.start() <= m.start() < f.end()), None)
            assert got and function, cmd
            after = text[m.start():function.end()].split(f'-o "{got[1]}"', 1)[1]
            first = after.find(f'"{got[1]}"')
            assert first >= 0 and after[:first].endswith("_download_matches "), cmd
            fetched.add(got[1])
    assert fetched >= {"$tmp/bun.zip", "$tmp/install.sh"} and keys == _APT_KEYS


_BASELINE_PS1 = (SCRIPTS / "install-baseline-tools.ps1").read_text()
_PS_DOWNLOAD = (r"(?i)\b(Invoke-WebRequest|Invoke-RestMethod|iwr|irm|curl|wget|Start-BitsTransfer)\b"
                r"|\.Download(File|String|Data)\w*\s*\(|\b(Net\.WebClient|HttpClient)\b")


def test_no_windows_installer_runs_what_it_fetched():
    """Every download in the two PowerShell installers' code writes a file
    whose first use is its check by SHA-256 (Test-Download), and no script
    they fetch is run. uv comes from its release zip, checked before it is
    unpacked, pipx by its exact version."""
    seen = 0
    for text in (_BASELINE_PS1, (REPO / "satellite" / "install.ps1").read_text()):
        code = _code_of(text, "`")
        assert not re.search(r"(?i)\bInvoke-Expression\b|\|\s*iex\b", code)
        for m in re.finditer(_PS_DOWNLOAD, code):
            cmd = _command_at(text, m.start(), "`")
            got = re.match(r"Invoke-WebRequest\b.* -OutFile (\$\w+)\b", cmd)
            assert got, cmd
            rest = code[m.start():]
            check = rest.find(f"Test-Download -File {got[1]} ")
            assert check > 0 and len(re.findall(re.escape(got[1]) + r"\b", rest[:check], re.I)) == 1, cmd
            seen += 1
    assert seen >= 1
    uv = _BASELINE_PS1[_BASELINE_PS1.index("=== uv"):_BASELINE_PS1.index("=== pipx")]
    assert "releases/download/$UvVersion/uv-$arch-pc-windows-msvc.zip" in uv
    check = uv.index("Test-Download -File $zip -Row $UvSha256[$arch] -Version $UvVersion -Tool 'uv'")
    assert check < uv.index("Expand-Archive")
    assert 'pip install --user --quiet "pipx==$PipxVersion"' in _BASELINE_PS1
    assert "--upgrade pipx" not in _BASELINE_PS1


def test_a_windows_person_without_admin_rights_is_told_what_was_skipped():
    """Git, the GitHub CLI and Node.js install for the whole machine: each
    sits behind Test-CanElevate, and what was skipped is said in one
    sentence. jq, ripgrep and Python install for the person."""
    rows = dict(re.findall(r"@\{ Id = '([^']+)';[^\n]*?(Machine = '[^']+')?\s*\}", _BASELINE_PS1))
    assert {i for i, m in rows.items() if m} == {"Git.Git", "GitHub.cli", "OpenJS.NodeJS.LTS"}
    assert "$pkg.ContainsKey('Machine') -and -not $canElevate" in _BASELINE_PS1
    assert "$canElevate = Test-CanElevate" in _BASELINE_PS1
    assert "Write-Warning (Get-AdminSkipSentence -Names $needAdmin)" in _BASELINE_PS1

# Oto Dock baseline dev tooling installer -- Windows.
#
# Parallel to scripts/install-baseline-tools.sh. Single source of truth
# for what a Windows satellite host needs:
#   Tier 1 (always): git, gh, python3 + pipx + sympy, node + npm + pnpm, uv,
#                    jq, ripgrep, curl (built-in on Win10+)
#   CLIs:    claude (npm), codex (npm)
#
# Idempotent -- re-running installs what is missing, upgrades an older uv or
# pnpm, moves the two CLIs to their pins, re-pins sympy and takes pip's latest
# pipx; the winget tools are left once present. Each
# install wrapped in try/catch so a single failure doesn't abort the
# whole run; final report lists any skipped tools.
#
# Usage (typically called from install.ps1, not run directly):
#     powershell -ExecutionPolicy Bypass -File install-baseline-tools.ps1
#
# Opt-outs (mirror the Linux script):
#     $env:SKIP_TIER_1        = "true"   # skip Tier 1 winget packages
#     $env:SKIP_CLAUDE_CLI    = "true"   # skip claude + codex npm installs

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
# Continue on per-package errors -- we want to install as much as
# possible even if individual packages fail.
$ErrorActionPreference = 'Continue'

# ---- Prereq check ------------------------------------------------------

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Warning "winget not found. This installer needs winget (Windows 10 1809+ or Windows 11)."
    Write-Warning "Install 'App Installer' from the Microsoft Store, or upgrade Windows."
    exit 1
}

# ---- Helpers -----------------------------------------------------------

function Refresh-Path {
    # winget installs update HKLM/HKCU PATH but the current PS session
    # doesn't see new entries until we rebuild $env:Path from the registry.
    $machine = [System.Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [System.Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
}

function Get-ToolVersion {
    # The first x.y.z of `<tool> --version`, $null when the tool is absent,
    # and '0.0' (older than any pin) when it is present but unreadable.
    param([string]$Name)
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) { return $null }
    $out = (& $Name --version 2>$null | Out-String)
    if ($out -match '(\d+\.\d+\.\d+)') { return $Matches[1] }
    return '0.0'
}

function Test-ResolvedCli {
    # After an install/upgrade, verify what the shell NOW resolves for the
    # bare name. The install placed the pinned copy in its own location, but
    # PATH may still resolve another install (e.g. a vendor's standalone
    # installer) -- the upgrade then silently changes nothing for anything
    # that spawns the bare name. Warn with every resolvable copy.
    param([string]$Label, [string]$Bin, [string]$Want)
    $now = $null
    $winner = Get-Command $Bin -ErrorAction SilentlyContinue
    if ($winner) {
        $verOut = (& $winner.Source --version 2>$null | Out-String)
        if ($verOut -match '(\d+\.\d+\.\d+)') { $now = $Matches[1] }
    }
    if ($now -eq $Want) {
        Write-Host "[baseline]   $Label resolves at pinned $Want" -ForegroundColor Green
        return
    }
    $nowText = if ($now) { $now } else { 'nothing' }
    Write-Warning "$Label`: '$Bin' still resolves $nowText - want $Want. Another install shadows the pinned copy on PATH:"
    foreach ($c in @(Get-Command $Bin -All -ErrorAction SilentlyContinue)) {
        $v = $null
        $o = (& $c.Source --version 2>$null | Out-String)
        if ($o -match '(\d+\.\d+\.\d+)') { $v = $Matches[1] }
        $vText = if ($v) { $v } else { 'unknown' }
        Write-Warning "  $($c.Source) ($vText)"
    }
    Write-Warning "Remove or upgrade the shadowing copy so '$Bin' resolves $Want."
}

function Invoke-Native {
    # Run a native command and capture all output (stdout + stderr) as
    # plain strings, then print only on failure. Without this wrapper, the
    # naive ``... 2>&1 | Out-String | Write-Host`` pattern PowerShell uses
    # everywhere renders each stderr line from native commands (npm, pip,
    # winget, etc.) as a scary multi-line ``NativeCommandError`` block --
    # even when the command's exit code was 0 and the stderr text was a
    # harmless info notice (e.g. pip's "A new release of pip is
    # available"). End-users running install.ps1 see red text and assume
    # something broke. Capturing into a variable + only echoing on real
    # failure (non-zero $LASTEXITCODE) keeps the install log clean.
    #
    # The ``ForEach-Object { "$_" }`` coercion is load-bearing: ErrorRecord
    # objects coming through ``2>&1`` are converted to their .ToString()
    # message text (single line) instead of being rendered by PowerShell's
    # default formatter (multi-line traceback). Without it, captured
    # output still prints as a fake traceback when echoed on failure.
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][scriptblock]$Cmd
    )
    $output = & $Cmd 2>&1 | ForEach-Object { "$_" }
    $exitCode = $LASTEXITCODE
    if ($exitCode -eq 0) {
        return $true
    }
    Write-Warning "[baseline]   $Name failed (exit $exitCode):"
    foreach ($line in $output) {
        if ($line) { Write-Host "    $line" }
    }
    return $false
}

function Test-Download {
    # A download runs or is installed only when its SHA-256 is the one
    # VERSIONS.md names for its version: Row is "<version>:<sha256>".
    param([string]$File, [string]$Row, [string]$Version, [string]$Tool)
    $want = @($Row.Split(':', 2))
    $sum = (Get-FileHash -Algorithm SHA256 -Path $File).Hash.ToLower()
    if ($want.Count -eq 2 -and $want[0] -eq $Version -and $sum -eq $want[1]) { return $true }
    Write-Warning "The download of $Tool is not the file this version of OtoDock expects, so it was not installed. Run this command again. If it says this again, OtoDock needs an update."
    return $false
}

function Test-CanElevate {
    # A member of Administrators (S-1-5-32-544), also when UAC lists the group
    # as used for deny only: that person can approve a machine-wide install.
    return [bool]((whoami /groups) -match 'S-1-5-32-544')
}

function Get-AdminSkipSentence {
    # What a person without admin rights did not get, in one sentence.
    param([string[]]$Names)
    $Names = @($Names)
    $list = if ($Names.Count -gt 1) { ($Names[0..($Names.Count - 2)] -join ', ') + ' and ' + $Names[-1] } else { $Names[0] }
    $verb = if ($Names.Count -gt 1) { 'were' } else { 'was' }
    $tail = if ($Names -contains 'Node.js') { ' Claude Code and Codex need Node.js. Ask an administrator to install it, then run this command again.' }
            elseif ($Names.Count -gt 1) { ' Ask an administrator to install them, then run this command again.' }
            else { ' Ask an administrator to install it, then run this command again.' }
    return "You are not an administrator of this computer, so $list $verb not installed.$tail"
}

function Get-RealPythonExe {
    # Absolute path to a REAL Python >=3.10 (the host floor: PYTHON_MIN_VERSION
    # in VERSIONS.md, pinned by satellite/tests/test_python_floor.py), or $null.
    #
    # Do NOT trust a bare `Get-Command python`: on a fresh Windows it resolves
    # to the Microsoft Store "App execution alias" stubs (python.exe /
    # python3.exe under %LOCALAPPDATA%\Microsoft\WindowsApps). Those satisfy
    # Get-Command but, when no real Python is installed, print "Python was not
    # found..." and exit 9009 -- they are not a usable interpreter, and a naive
    # "already present" check on them skips the real winget install (which then
    # breaks pipx and the satellite venv). So actually run `--version`, require
    # exit 0 + a "Python X.Y" (>=3.10) banner, and reject the stub's redirect
    # notice. This script runs with $ErrorActionPreference='Continue', so the
    # stub's stderr can't abort us here.
    $cands = @()
    foreach ($name in @('python', 'python3')) {
        $g = Get-Command $name -ErrorAction SilentlyContinue
        if ($g -and $g.Source) { $cands += $g.Source }
    }
    # The py launcher (ships with a real install) can name sys.executable.
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py -and $py.Source) {
        $exe = (& $py.Source -3 -c "import sys; print(sys.executable)" 2>&1 |
                ForEach-Object { "$_" } | Select-Object -Last 1)
        if ($exe) { $cands += "$exe".Trim() }
    }
    foreach ($exe in $cands) {
        if (-not $exe -or -not (Test-Path $exe)) { continue }
        $out = (& $exe --version 2>&1 | ForEach-Object { "$_" }) -join "`n"
        if ($LASTEXITCODE -eq 0 -and
            $out -notmatch 'was not found|Microsoft Store|App execution alias' -and
            $out -match 'Python (\d+)\.(\d+)') {
            if ([int]$matches[1] -gt 3 -or ([int]$matches[1] -eq 3 -and [int]$matches[2] -ge 10)) {
                return $exe
            }
        }
    }
    return $null
}

function Install-WingetPackage {
    param(
        [Parameter(Mandatory)] [string] $Id,
        [string] $DisplayName = $Id,
        [string] $CheckCmd = '',
        [scriptblock] $Probe = $null
    )
    # Fast skip: if the tool is already present, don't pay winget's slow
    # network "is there an upgrade?" round-trip (the catalog query takes
    # several seconds even when nothing has changed). A custom -Probe (used for
    # Python, whose WindowsApps "App execution alias" stub would fool a bare
    # Get-Command into reporting a usable interpreter that isn't there) takes
    # precedence over the name-on-PATH -CheckCmd test. Pairing-time baseline
    # only needs these tools PRESENT; upgrading them is the user's call (uv,
    # pnpm and the CLIs have their own pinned steps below).
    $present = $false
    if ($Probe) {
        $present = [bool](& $Probe)
    } elseif ($CheckCmd -and (Get-Command $CheckCmd -ErrorAction SilentlyContinue)) {
        $present = $true
    }
    if ($present) {
        Write-Host "[baseline]   $DisplayName already present -- skipping" -ForegroundColor Green
        return $true
    }
    Write-Host "[baseline] $DisplayName ($Id) - downloading via winget..." -ForegroundColor Cyan
    try {
        # `Start-Process -NoNewWindow -Wait` runs winget as a CHILD process
        # that inherits this PowerShell's console handles (stdin/stdout/stderr)
        # directly. winget then sees a real TTY and renders its live progress
        # bar (downloaded MiB / total MiB - percent - speed - ETA) straight to
        # the screen. The direct `& winget ...` syntax instead pipes stdout
        # through PowerShell's stream machinery, which winget detects as "not
        # a TTY" and silently downgrades to no-progress output -- defeating
        # the cyan header's intent.
        #
        # `-PassThru` returns the Process object so we can read `.ExitCode`
        # (LASTEXITCODE is not reliably set through Start-Process).
        # `--disable-interactivity` blocks Y/N consent prompts only -- it does
        # NOT suppress progress bars (distinct from `--silent`, which we
        # intentionally don't pass).
        $proc = Start-Process winget `
            -ArgumentList @(
                'install', '--id', $Id, '--exact',
                '--accept-source-agreements', '--accept-package-agreements',
                '--disable-interactivity'
            ) `
            -NoNewWindow -Wait -PassThru
        $rc = $proc.ExitCode
        if ($rc -eq 0 -or $rc -eq -1978335189) {
            # -1978335189 = NO_APPLICABLE_UPGRADE (already at latest).
            Write-Host "[baseline]   $DisplayName OK" -ForegroundColor Green
            return $true
        }
        Write-Warning "[baseline]   $DisplayName failed (winget exit $rc) -- continuing"
        return $false
    } catch {
        Write-Warning "[baseline]   $DisplayName error: $_ -- continuing"
        return $false
    }
}

# ---- Tier 1 ------------------------------------------------------------

$skipped = @()

if ($env:SKIP_TIER_1 -ne 'true') {
    Write-Host ""
    Write-Host "=== Tier 1: coding essentials ===" -ForegroundColor Yellow
    # Python uses a -Probe (real-interpreter test) instead of -CheckCmd: a bare
    # `Get-Command python` is satisfied by the Microsoft Store "App execution
    # alias" stub, which would wrongly skip the real winget install on a fresh
    # machine. See Get-RealPythonExe.
    # Git, the GitHub CLI and Node.js install for the whole machine, which
    # needs an administrator; jq, ripgrep and winget's Python install for the
    # person. Without admin rights a missing machine-wide package is skipped.
    $tier1 = @(
        @{ Id = 'Git.Git';                       Name = 'Git';           Check = 'git';  Machine = 'Git' }
        @{ Id = 'GitHub.cli';                    Name = 'GitHub CLI';    Check = 'gh';   Machine = 'the GitHub command' }
        @{ Id = 'Python.Python.3.12';            Name = 'Python 3.12';   Probe = { [bool](Get-RealPythonExe) } }
        @{ Id = 'OpenJS.NodeJS.LTS';             Name = 'Node.js (LTS)'; Check = 'node'; Machine = 'Node.js' }
        @{ Id = 'jqlang.jq';                     Name = 'jq';            Check = 'jq' }
        @{ Id = 'BurntSushi.ripgrep.MSVC';       Name = 'ripgrep';       Check = 'rg' }
    )
    $canElevate = Test-CanElevate
    $needAdmin = @()
    foreach ($pkg in $tier1) {
        $check = if ($pkg.ContainsKey('Check')) { $pkg['Check'] } else { '' }
        $probe = if ($pkg.ContainsKey('Probe')) { $pkg['Probe'] } else { $null }
        if ($pkg.ContainsKey('Machine') -and -not $canElevate -and -not (Get-Command $check -ErrorAction SilentlyContinue)) {
            $needAdmin += $pkg['Machine']
            $skipped += $pkg.Name
            continue
        }
        if (-not (Install-WingetPackage -Id $pkg.Id -DisplayName $pkg.Name `
                                        -CheckCmd $check -Probe $probe)) {
            $skipped += $pkg.Name
        }
    }
    if ($needAdmin.Count -gt 0) { Write-Warning (Get-AdminSkipSentence -Names $needAdmin) }
    Refresh-Path
} else {
    Write-Host "Skipping Tier 1 (SKIP_TIER_1=true)"
}

# ---- Tier 2 (optional heavies) ----------------------------------------

# No Tier 2 winget installs on Windows. Office / PDF / image editing
# live in file-tools-mcp (Docker, on the proxy host); video work lives
# in video-mcp. Bash-pipeline PDF / SQLite tooling on Windows is left
# to the user since winget packages for poppler / sqlite are not
# canonical -- agents on Windows route through the MCPs.

# ---- uv (its release zip, checked) --------------------------------------

Write-Host ""
Write-Host "=== uv (Python version manager) ===" -ForegroundColor Yellow
# PINNED to an exact version (uv is 0.x + fast-moving). Keep in sync with
# VERSIONS.md (UV_VERSION and its two SHA-256 rows): the release zip for this
# machine's architecture, checked before it is unpacked. No script runs.
# An installed uv older than the pin is upgraded; a newer one is left alone.
$UvVersion = if ($env:UV_VERSION) { $env:UV_VERSION } else { '0.13.7' }
$UvSha256 = @{
    'x86_64'  = if ($env:UV_SHA256_WINDOWS_X86_64) { $env:UV_SHA256_WINDOWS_X86_64 } else { '0.13.7:0cdc5b38fe5a8168ed6a25814f5ba43c21d313dd3187314fccb37b7cec46e021' }
    'aarch64' = if ($env:UV_SHA256_WINDOWS_AARCH64) { $env:UV_SHA256_WINDOWS_AARCH64 } else { '0.13.7:505d9e65e7692bac3ddf98c66754aa26c5050c409c184af30a881a0a72cc85e3' }
}
$uvHave = Get-ToolVersion 'uv'
if ($uvHave -and ([version]$uvHave -ge [version]$UvVersion)) {
    Write-Host "[baseline] uv $uvHave present (pin $UvVersion)" -ForegroundColor Green
} else {
    $zip = Join-Path $env:TEMP "otodock-uv-$UvVersion.zip"
    try {
        $over = if ($uvHave) { " over $uvHave" } else { '' }
        $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'aarch64' } else { 'x86_64' }
        Write-Host "[baseline] installing uv $UvVersion$over ($arch) from its release zip..."
        Invoke-WebRequest -UseBasicParsing -OutFile $zip `
            -Uri "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-$arch-pc-windows-msvc.zip"
        if (-not (Test-Download -File $zip -Row $UvSha256[$arch] -Version $UvVersion -Tool 'uv')) {
            throw "its SHA-256 is not the pinned one"
        }
        # %USERPROFILE%\.local\bin, on the person's PATH, where the
        # satellite looks for uv.
        $uvPath = Join-Path $env:USERPROFILE ".local\bin"
        New-Item -ItemType Directory -Force -Path $uvPath | Out-Null
        Expand-Archive -Path $zip -DestinationPath $uvPath -Force
        $userPath = [System.Environment]::GetEnvironmentVariable('Path', 'User')
        if (-not (($userPath -split ';') -contains $uvPath)) {
            [System.Environment]::SetEnvironmentVariable('Path', "$uvPath;$userPath", 'User')
        }
        $env:Path = "$uvPath;$env:Path"
        Write-Host "[baseline]   uv OK" -ForegroundColor Green
        Test-ResolvedCli -Label 'uv' -Bin 'uv' -Want $UvVersion
    } catch {
        if ($uvHave) {
            Write-Warning "[baseline]   uv $UvVersion did not install -- $uvHave stays: $_"
        } else {
            Write-Warning "[baseline]   uv install failed: $_"
            $skipped += 'uv'
        }
    } finally {
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
    }
}

# ---- pipx (via Python pip) ---------------------------------------------
#
# Resolve a REAL python (not the WindowsApps Store stub) and invoke it by
# absolute path -- `& $realPy` -- so pipx installs even if the stub still
# shadows bare `python` on this session's PATH. After Tier 1 above installed
# Python.Python.3.12 (+ Refresh-Path), this is that freshly-installed
# interpreter.

Write-Host ""
Write-Host "=== pipx ===" -ForegroundColor Yellow
# PINNED (VERSIONS.md PIPX_VERSION), the newest pipx that runs on the host floor.
$PipxVersion = if ($env:PIPX_VERSION) { $env:PIPX_VERSION } else { '1.17.12' }
$realPy = Get-RealPythonExe
if ($realPy) {
    # .GetNewClosure() binds $realPy into the scriptblock so it resolves when
    # Invoke-Native runs the block in its own scope.
    if (Invoke-Native -Name 'pipx' -Cmd ({
        & $realPy -m pip install --user --quiet "pipx==$PipxVersion"
    }).GetNewClosure()) {
        Write-Host "[baseline]   pipx OK" -ForegroundColor Green
    } else {
        $skipped += 'pipx'
    }
} else {
    Write-Warning "[baseline]   pipx skipped -- no real Python found (Store alias only)."
    $skipped += 'pipx'
}

# ---- sympy (via Python pip) --------------------------------------------
#
# Symbolic maths in the agents' python -- the file-tools maths workflow
# (transcribe LaTeX -> compute -> write equations back). Keep the pin in
# sync with VERSIONS.md (SYMPY_VERSION).

Write-Host ""
Write-Host "=== sympy ===" -ForegroundColor Yellow
if ($realPy) {
    if (Invoke-Native -Name 'sympy' -Cmd ({
        & $realPy -m pip install --user --quiet sympy==1.14.0
    }).GetNewClosure()) {
        Write-Host "[baseline]   sympy OK" -ForegroundColor Green
    } else {
        $skipped += 'sympy'
    }
} else {
    Write-Warning "[baseline]   sympy skipped -- no real Python found (Store alias only)."
    $skipped += 'sympy'
}

# ---- pnpm + claude + codex (via npm) ----------------------------------

if (Get-Command npm -ErrorAction SilentlyContinue) {
    Write-Host ""
    Write-Host "=== npm-installed tools ===" -ForegroundColor Yellow

    # pnpm: absent or older than the pin is installed through npm, a newer
    # one is left alone. The version check is a local --version, so the slow
    # `npm install -g` registry round trip runs only when something moves.
    # PINNED -- keep PnpmVersion in sync with VERSIONS.md (PNPM_VERSION).
    # --allow-scripts: pnpm 12's install step puts its native binary at the
    # bin path; npm 12 skips it by default and leaves a shim that needs Node.
    $PnpmVersion = if ($env:PNPM_VERSION) { $env:PNPM_VERSION } else { '12.16.1' }
    $pnpmHave = Get-ToolVersion 'pnpm'
    if ($pnpmHave -and ([version]$pnpmHave -ge [version]$PnpmVersion)) {
        Write-Host "[baseline]   pnpm $pnpmHave present (pin $PnpmVersion)" -ForegroundColor Green
    } else {
        Write-Host "[baseline] pnpm $PnpmVersion..."
        if (Invoke-Native -Name 'pnpm' -Cmd { npm install -g --allow-scripts=pnpm "pnpm@$PnpmVersion" }) {
            Write-Host "[baseline]   pnpm OK" -ForegroundColor Green
            Test-ResolvedCli -Label 'pnpm' -Bin 'pnpm' -Want $PnpmVersion
        } elseif ($pnpmHave) {
            Write-Warning "[baseline]   pnpm $PnpmVersion did not install -- $pnpmHave stays"
        } else {
            $skipped += 'pnpm'
        }
    }

    # Pinned CLI versions -- keep in sync with VERSIONS.md (CLAUDE_CODE_VERSION /
    # CODEX_VERSION). Mirrors install-baseline-tools.sh: the platform runs a
    # VERIFIED CLI (in-app auto-update disabled), so a mismatched install is
    # UPGRADED to the pin, not skipped.
    $ClaudeCodeVersion = if ($env:CLAUDE_CODE_VERSION) { $env:CLAUDE_CODE_VERSION } else { '2.1.346' }
    $CodexVersion      = if ($env:CODEX_VERSION) { $env:CODEX_VERSION } else { '0.177.4' }

    function Install-PinnedCli {
        # Install OR upgrade an npm-global CLI to the EXACT pinned version.
        param([string]$Label, [string]$Pkg, [string]$BinCmd, [string]$Want)
        $have = $null
        if (Get-Command $BinCmd -ErrorAction SilentlyContinue) {
            $verOut = (& $BinCmd --version 2>$null | Out-String)
            if ($verOut -match '(\d+\.\d+\.\d+)') { $have = $Matches[1] }
            if ($have -eq $Want) {
                Write-Host "[baseline]   $Label at pinned $Want" -ForegroundColor Green
                return $true
            }
            Write-Host "[baseline] Upgrading $Label $have -> $Want..."
        } else {
            Write-Host "[baseline] Installing $Label $Want..."
        }
        # --allow-scripts lets the CLI's own install step run under npm 12,
        # which blocks it by default (Claude Code's puts its native binary in
        # place; without it `claude` is a stub that exits 1).
        $spec = "$Pkg@$Want"
        $allow = "--allow-scripts=$Pkg"
        $installed = (Invoke-Native -Name "$Label (npm)" -Cmd ({ npm install -g $allow $spec }.GetNewClosure()))
        if ($installed) {
            Test-ResolvedCli -Label $Label -Bin ($BinCmd -replace '\.cmd$', '') -Want $Want
        }
        return $installed
    }

    if ($env:SKIP_CLAUDE_CLI -ne 'true') {
        if (Install-PinnedCli -Label 'claude-code' -Pkg '@anthropic-ai/claude-code' -BinCmd 'claude.cmd' -Want $ClaudeCodeVersion) {
            Write-Host "[baseline]   claude-code OK" -ForegroundColor Green
        } else {
            $skipped += 'claude-code (npm)'
        }
        if (Install-PinnedCli -Label 'codex' -Pkg '@openai/codex' -BinCmd 'codex.cmd' -Want $CodexVersion) {
            Write-Host "[baseline]   codex OK" -ForegroundColor Green
        } else {
            $skipped += 'codex (npm)'
        }
    } else {
        Write-Host "Skipping claude/codex (SKIP_CLAUDE_CLI=true)"
    }
} else {
    Write-Warning "npm not found after baseline install -- claude/codex/pnpm skipped"
    $skipped += 'claude-code, codex, pnpm (npm missing)'
}

# ---- Summary ----------------------------------------------------------

Write-Host ""
if ($skipped.Count -eq 0) {
    Write-Host "[baseline] all tools installed successfully." -ForegroundColor Green
} else {
    Write-Warning "[baseline] some tools were skipped:"
    foreach ($t in $skipped) { Write-Warning "  - $t" }
    Write-Warning "These can be installed manually later. Run this script again or"
    Write-Warning "use winget/npm directly."
}

# Oto Dock Satellite -- per-user logon-task entry point (Windows).
#
# The OtoDockSatellite Scheduled Task runs THIS script (not `python -m
# satellite` directly) so we can perform the auto-update swap BEFORE Python
# imports the satellite package. On Windows, Python locks loaded .py/.pyd
# files, so renaming the running satellite/ dir from within Python fails
# mid-swap. When the satellite stages an update it extracts to satellite.new/,
# writes the .update-pending marker, and exits; the task restarts us here and
# the swap happens before any Python imports.
#
# The task is registered (install.ps1) with WorkingDirectory = <OtoDock>
# (the PARENT of the dir we may rename), so the swap's `Move-Item $SatDir`
# never fails with "directory in use as the current working directory".
#
# The task brings back neither a clean exit nor a program that started and
# died, so the runner starts a program that ended with an error again
# itself, each time through the swap section first: the boot guard's own
# counter then rolls a bad update back. A clean exit ends the runner.
#
# Windows runs this file under Windows PowerShell 5.1: no syntax that only
# PowerShell 7 reads (satellite/tests/test_runner_script.py lists it).

# The task passes none of these. A run shorter than QuickExitS is a quick
# death, PausesS are the waits before the next start after the first,
# second and later ones, and MaxQuickExits in a row end the runner until
# the next start. SwapTries bounds each folder swap's tries.
param(
    [double]$QuickExitS = 600,
    [string]$PausesS = '10,30,60',
    [int]$MaxQuickExits = 5,
    [int]$SwapTries = 12
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Encoding env: keep mojibake out of the log and unbuffer stdout so the
# log stays live.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUNBUFFERED = '1'

# Resolve paths from this script's location so it works regardless of the
# task's working directory. $PSScriptRoot is always <OtoDock>\satellite\.
$SatDir = $PSScriptRoot
$OtoDir = Split-Path -Parent $SatDir
$Marker = Join-Path $OtoDir ".update-pending"
$RollbackMarker = Join-Path $OtoDir ".rollback-pending"
$UpdateInProgress = Join-Path $OtoDir ".update_in_progress"
$SatNew = Join-Path $OtoDir "satellite.new"
$SatPrev = Join-Path $OtoDir "satellite.previous"
$LogFile = Join-Path $OtoDir "satellite.log"
$RunnerLog = Join-Path $OtoDir "runner.log"

# Append-only runner log so the auto-update SWAP outcome is VISIBLE. The Python
# daemon owns satellite.log; runner.ps1's swap runs pre-import and previously
# left NO trace anywhere, so a silently-failed swap (the slow-Windows-laptop
# orphan-lock) looked like nothing happened. Add-Content is wrapped +
# SilentlyContinue so a logging hiccup can NEVER break the launch (the same
# reason we never stream-redirect to satellite.log -- see the hand-off note below).
function Log-Runner {
    param([string]$Message)
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [runner] $Message"
    Write-Host $line
    # Cap runner.log so it can't grow unbounded over many restarts/updates: when
    # it passes ~1 MB keep only the last 200 lines. Best-effort + SilentlyContinue
    # so a logging hiccup can NEVER break the launch.
    try {
        if ((Test-Path -LiteralPath $RunnerLog) -and
            ([System.IO.FileInfo]::new($RunnerLog).Length -gt 1MB)) {
            $tail = Get-Content -LiteralPath $RunnerLog -Tail 200 -ErrorAction SilentlyContinue
            Set-Content -LiteralPath $RunnerLog -Value $tail -ErrorAction SilentlyContinue
        }
    } catch { }
    try { Add-Content -LiteralPath $RunnerLog -Value $line -ErrorAction SilentlyContinue } catch { }
}

# Retrying directory swap: Windows / Defender briefly hold handles on
# freshly-written venv files; the lock surfaces as IOException OR
# UnauthorizedAccessException ("Access is denied"), so we catch ALL
# exceptions. Returns $true on success. On a failed second move it rolls the
# first move back so the box is never left without $Dst (the half-swap wedge
# that bricked the 0.4.27 auto-update).
function Invoke-DirSwap {
    param([string]$Src, [string]$Dst, [string]$Backup)
    $maxAttempts = [Math]::Max($SwapTries, 1)
    $delayMs = 250
    for ($i = 1; $i -le $maxAttempts; $i++) {
        $movedToBackup = $false
        try {
            if (Test-Path $Backup) {
                Remove-Item $Backup -Recurse -Force -ErrorAction SilentlyContinue
                if (Test-Path $Backup) { cmd.exe /c rmdir /s /q "$Backup" 2>&1 | Out-Null }
            }
            if (Test-Path $Dst) {
                Move-Item $Dst $Backup -Force -ErrorAction Stop
                $movedToBackup = $true
            }
            Move-Item $Src $Dst -Force -ErrorAction Stop
            return $true
        } catch {
            if ($movedToBackup -and -not (Test-Path $Dst)) {
                # Second move failed -> undo the first so $Dst always exists.
                try { Move-Item $Backup $Dst -Force -ErrorAction Stop } catch { }
            }
            if ($i -eq $maxAttempts) {
                Log-Runner "swap FAILED after $maxAttempts attempts ($($_.Exception.GetType().Name)): $_"
                return $false
            }
            Log-Runner "swap attempt $i blocked ($($_.Exception.GetType().Name)); retrying in ${delayMs}ms"
            Start-Sleep -Milliseconds $delayMs
            $delayMs = [Math]::Min($delayMs * 2, 4000)
        }
    }
    return $false
}

# Log rotation is owned by the Python daemon (RotatingFileHandler on
# $env:OTO_SATELLITE_LOG, set just before the launch below) -- runner.ps1 does
# not touch the log file.

# The swap section, run before every start (pre-import, so no satellite
# files are open).
function Invoke-PendingSwap {
    # Boot-guard rollback. The daemon's crash-loop detector can't swap back
    # in-process on Windows (the running venv is locked), so it drops
    # .rollback-pending and relaunches us. Restore the last known-good code
    # from satellite.previous\ BEFORE any Python import. Checked first: a
    # rollback supersedes any pending forward update.
    if (Test-Path $RollbackMarker) {
        Log-Runner "applying boot-guard rollback (satellite.previous -> satellite)..."
        if (-not (Test-Path $SatPrev)) {
            Log-Runner ".rollback-pending present but satellite.previous\ missing -- clearing"
        } elseif (Invoke-DirSwap -Src $SatPrev -Dst $SatDir -Backup $SatNew) {
            # The broken build is stashed at satellite.new (cleared on the
            # next successful update).
            Log-Runner "rollback done"
        } else {
            # .rollback-pending stays: the next pass or start tries the
            # rollback again. (The boot guard removed its own marker before it
            # asked for the rollback, so the broken build starts meanwhile
            # with no count.)
            Log-Runner "rollback swap FAILED -- leaving .rollback-pending for the next try"
            return
        }
        Remove-Item $RollbackMarker -Force -ErrorAction SilentlyContinue
        Remove-Item $UpdateInProgress -Force -ErrorAction SilentlyContinue
    }

    # Apply a staged auto-update.
    elseif (Test-Path $Marker) {
        Log-Runner "applying staged update (satellite.new -> satellite)..."
        if (-not (Test-Path $SatNew)) {
            Log-Runner ".update-pending present but satellite.new\ missing -- clearing marker"
            Remove-Item $Marker -Force -ErrorAction SilentlyContinue
        } elseif (Invoke-DirSwap -Src $SatNew -Dst $SatDir -Backup $SatPrev) {
            # The current build is backed up at satellite.previous (the
            # rollback copy the boot guard / auth-finalize remove once the
            # new code authenticates). Marker cleared only AFTER the swap.
            Remove-Item $Marker -Force -ErrorAction SilentlyContinue
            Log-Runner "swap done -- now running the staged version"
        } else {
            # Marker left in place: the next start retries once the lock
            # clears. Invoke-DirSwap did NOT leave a half-swapped tree, so
            # the OLD code still runs meanwhile.
            Log-Runner "swap NOT applied -- leaving .update-pending; OLD code runs (will retry next start)"
        }
    }
}

$Pauses = @($PausesS -split ',' | ForEach-Object { [double]$_ })
$quickDeaths = 0

while ($true) {
    # Each pass starts where the task starts the runner: the swap fails from
    # inside satellite\, and the launch below leaves 'Continue' set.
    Set-Location $OtoDir
    $ErrorActionPreference = 'Stop'
    Invoke-PendingSwap

    # Move into the satellite dir so `python -m satellite` resolves the
    # nested package layout (<SatDir>\satellite\__init__.py).
    Set-Location $SatDir

    $Python = Join-Path $SatDir "venv\Scripts\python.exe"
    if (-not (Test-Path $Python)) {
        Log-Runner "python.exe not found at $Python"
        exit 1
    }

    # Friendly process name: copy python.exe -> OtoDockSatellite.exe so Task
    # Manager shows "OtoDockSatellite.exe" instead of "python.exe". python.exe
    # from `python -m venv` is a true interpreter on Windows (not a stub), so a
    # byte copy preserves all behaviour. -Force overwrites any prior copy
    # (idempotent; survives auto-update venv recreation because it runs before
    # every start).
    $Branded = Join-Path $SatDir "venv\Scripts\OtoDockSatellite.exe"
    try {
        Copy-Item $Python $Branded -Force
    } catch {
        Write-Warning "[runner] failed to create $Branded ($_); falling back to python.exe"
        $Branded = $Python
    }

    # Hand off to Python. The daemon writes its OWN log file (see
    # __main__._setup_logging, which adds a FileHandler on
    # $env:OTO_SATELLITE_LOG) -- runner.ps1 does NOT redirect the streams.
    # Reason: the satellite logs to stderr, and a PowerShell stream redirect
    # (`*>> $LogFile`) under `$ErrorActionPreference='Stop'` promotes the
    # FIRST native-stderr line to a terminating "NativeCommandError", killing
    # the daemon on its very first log line and leaving an empty log. Letting
    # Python own the file sidesteps PowerShell's stream machinery entirely.
    # 'Continue' keeps the daemon's own non-zero exit from being re-raised
    # before the loop reads it. A launch that never started reads as exit 1.
    $ErrorActionPreference = 'Continue'
    $env:OTO_SATELLITE_LOG = $LogFile
    $global:LASTEXITCODE = 1
    $started = Get-Date
    & $Branded -m satellite
    $code = $global:LASTEXITCODE
    $ranS = ((Get-Date) - $started).TotalSeconds

    # A clean exit ends the runner: an update's or a rollback's relaunch, an
    # uninstall, a second program that left.
    if ($code -eq 0) {
        exit 0
    }
    if ($ranS -ge $QuickExitS) {
        $quickDeaths = 0
    } else {
        $quickDeaths = $quickDeaths + 1
    }
    if ($quickDeaths -ge $MaxQuickExits) {
        Log-Runner "The program stopped $MaxQuickExits times soon after its start, so it is not started again until the next sign-in."
        exit $code
    }
    $pause = $Pauses[[Math]::Min([Math]::Max($quickDeaths, 1), $Pauses.Count) - 1]
    Log-Runner "the program ended with exit code $code after $([int]$ranS) s -- starting it again in $pause s"
    Start-Sleep -Milliseconds ([int]($pause * 1000))
}

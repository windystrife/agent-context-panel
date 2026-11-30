# Keeps the Qwen Code Desktop context monitor running for this Windows session.
# Launched hidden from the Startup folder by install-autostart.ps1.
#
# Why a loop rather than a one-shot start: the monitor runs inside WSL, and WSL
# can be shut down underneath it mid-session. That has happened: the monitor
# printed its banner, then got a clean SIGTERM with no error. A one-shot start
# would leave the in-app panel on "monitor off" until the next logon; this
# brings it back within about 10 seconds instead.
#
# Dead drive mount: a WSL drive mount (/mnt/h, /mnt/c) can also die while the
# distro keeps running. Every read then fails with EIO, so the monitor saw no
# data at all, and restarting only the monitor does not help: a new wsl session
# joins the same dead mount. monitor.py now exits with 75 when that happens, and
# this launcher answers with "wsl --terminate <distro>", which brings the
# mounts back. It does not do that while any other wsl.exe is running (someone
# else's work would be killed with it), nor more than once per 10 minutes.
#
# ASCII only on purpose: Windows PowerShell 5.1 reads a BOM-less .ps1 as ANSI.

$ErrorActionPreference = 'Continue'
$distro  = $env:WSL_DISTRO        # unset = the default WSL distro
$port    = 8098
$log     = Join-Path $env:LOCALAPPDATA 'qwen-ctx-monitor.log'

$EXIT_MOUNT_DEAD     = 75         # must match EXIT_MOUNT_DEAD in monitor.py
$REPAIR_MIN_INTERVAL = 600        # seconds between two distro restarts
$BACKOFF_SECONDS     = 300        # wait after declining to restart
$script:lastRepair   = [datetime]::MinValue

function Invoke-Wsl([string[]]$argv) {
    if ($distro) { & wsl.exe -d $distro @argv } else { & wsl.exe @argv }
}

function Write-Log([string]$msg) {
    try { Add-Content -LiteralPath $log -Value ("{0}  {1}" -f (Get-Date -Format s), $msg) } catch { }
}

function Test-MonitorUp {
    try {
        $r = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/api/stats" -f $port) -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

# wsl.exe processes that are not this launcher's own (or its descendants'):
# a terminal, VS Code Remote-WSL, a build. Restarting the distro would kill them.
function Get-OtherWslProcesses {
    $all  = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    $mine = @{ $PID = $true }
    $grew = $true
    while ($grew) {
        $grew = $false
        foreach ($p in $all) {
            if (-not $mine.ContainsKey([int]$p.ProcessId) -and $mine.ContainsKey([int]$p.ParentProcessId)) {
                $mine[[int]$p.ProcessId] = $true
                $grew = $true
            }
        }
    }
    return @($all | Where-Object { $_.Name -eq 'wsl.exe' -and -not $mine.ContainsKey([int]$_.ProcessId) })
}

# Called after the monitor exited with EXIT_MOUNT_DEAD. Returns the number of
# seconds to wait before starting the monitor again.
function Repair-DeadMount {
    if (-not $script:distroName) {
        Write-Log "dead WSL mount reported, but the distro name is unknown; not restarting it"
        return $BACKOFF_SECONDS
    }
    $since = ((Get-Date) - $script:lastRepair).TotalSeconds
    if ($since -lt $REPAIR_MIN_INTERVAL) {
        Write-Log ("dead WSL mount again {0:N0} s after the last distro restart; not restarting again" -f $since)
        return $BACKOFF_SECONDS
    }
    $others = @(Get-OtherWslProcesses)
    if ($others.Count -gt 0) {
        Write-Log ("dead WSL mount reported, but {0} other wsl.exe running (pid {1}); not restarting {2}" -f `
            $others.Count, (($others | ForEach-Object { $_.ProcessId }) -join ','), $script:distroName)
        return $BACKOFF_SECONDS
    }
    Write-Log ("dead WSL mount reported; wsl --terminate {0}" -f $script:distroName)
    & wsl.exe --terminate $script:distroName *> $null
    Write-Log ("wsl --terminate {0} exited with code {1}" -f $script:distroName, $LASTEXITCODE)
    $script:lastRepair = Get-Date
    return 10
}

# ---- main ------------------------------------------------------------------
# Skipped when this file is dot-sourced (tests load the functions only).
if ($MyInvocation.InvocationName -ne '.') {

    # This script's own folder, as a path inside WSL, so the launcher works from
    # wherever the repository is checked out instead of one hard-coded location.
    $workdir = (Invoke-Wsl @('-e', 'wslpath', '-a', ($PSScriptRoot -replace '\\', '/')) | Out-String).Trim()

    # Which distro to restart on a dead mount. Linux-side files still work when
    # the drive mounts are dead, so asking the distro itself is reliable.
    $script:distroName = $distro
    if (-not $script:distroName) {
        $script:distroName = (Invoke-Wsl @('-e', 'sh', '-c', 'echo $WSL_DISTRO_NAME') | Out-String).Trim()
    }

    Write-Log ("launcher started, pid {0}, distro '{1}'" -f $PID, $script:distroName)
    while ($true) {
        if (Test-MonitorUp) {
            # Already served, e.g. by a manual run. Do not start a second copy that
            # would only die on "address already in use"; just look again later.
            Start-Sleep -Seconds 30
            continue
        }
        Write-Log "starting monitor"
        Invoke-Wsl @('-e', 'bash', '-c', ("cd '{0}' && exec python3 monitor.py --port {1}" -f $workdir, $port)) *> $null
        $code = $LASTEXITCODE
        if ($code -eq $EXIT_MOUNT_DEAD) {
            Write-Log ("monitor exited with code {0} (dead WSL drive mount)" -f $code)
            $wait = Repair-DeadMount
        } else {
            $wait = 10
        }
        Write-Log ("monitor exited with code {0}; restarting in {1} s" -f $code, $wait)
        Start-Sleep -Seconds $wait
    }
}

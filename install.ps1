# 1-command Windows 10/11 installer for `ags` (PowerShell)
$ErrorActionPreference = "Stop"

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BinDir = Join-Path $HOME ".local\bin"

# 1. Locate Python 3.11+
$PythonExe = $null
foreach ($cand in @("python", "python3", "py")) {
    $cmd = Get-Command $cand -ErrorAction SilentlyContinue
    if ($cmd) {
        try {
            if ($cand -eq "py") {
                $ok = & py -3 -c "import sys; print(sys.executable if sys.version_info >= (3, 11) else '')" 2>$null
            } else {
                $ok = & $cmd.Source -c "import sys; print(sys.executable if sys.version_info >= (3, 11) else '')" 2>$null
            }
            if ($ok -and (Test-Path $ok.Trim())) {
                $PythonExe = $ok.Trim()
                break
            }
        } catch {}
    }
}

if (-not $PythonExe) {
    Write-Error "Error: Python 3.11+ is required. Install Python from https://www.python.org/downloads/ or 'winget install Python.Python.3.12'."
    exit 1
}

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

# 2. Write `ags.cmd` launcher into ~/.local/bin
$AgsEntry = Join-Path $RepoDir "ags"
$LauncherCmd = Join-Path $BinDir "ags.cmd"
$CmdContent = "@echo off`r`n`"$PythonExe`" `"$AgsEntry`" %*`r`n"
Set-Content -Path $LauncherCmd -Value $CmdContent -Encoding UTF8

# 3. Compile or download the zero-dependency native Go ConPTY daemon (`ags-pty-daemon-windows-<arch>.exe`)
$Arch = if ($env:PROCESSOR_ARCHITECTURE -match "ARM64") { "arm64" } else { "amd64" }
$DaemonName = "ags-pty-daemon-windows-$Arch.exe"
$PkgBinDir = Join-Path $RepoDir "ags_pkg\bin"
New-Item -ItemType Directory -Force -Path $PkgBinDir | Out-Null
$DaemonDest = Join-Path $PkgBinDir $DaemonName

$BuiltGo = $false
$GoCmd = Get-Command "go" -ErrorAction SilentlyContinue
if (-not $GoCmd -and (Test-Path "C:\Program Files\Go\bin\go.exe")) {
    $GoCmd = Get-Item "C:\Program Files\Go\bin\go.exe"
}

$GoSrcDir = Join-Path $RepoDir "go_daemon"
if ($GoCmd -and (Test-Path $GoSrcDir)) {
    try {
        Push-Location $GoSrcDir
        $env:CGO_ENABLED = "0"
        $GoPath = if ($GoCmd.Source) { $GoCmd.Source } else { $GoCmd.FullName }
        & $GoPath build -trimpath -ldflags="-s -w" -o $DaemonDest .
        if ($LASTEXITCODE -eq 0 -and (Test-Path $DaemonDest)) {
            Write-Host "[OK] Compiled native Go ConPTY hot-path daemon -> ags_pkg\bin\$DaemonName" -ForegroundColor Green
            $BuiltGo = $true
        }
    } catch {
    } finally {
        Pop-Location
    }
}

if (-not $BuiltGo -and -not (Test-Path $DaemonDest)) {
    $ReleaseUrl = "https://github.com/potaytoe-one/ags/releases/latest/download/$DaemonName"
    try {
        Write-Host "Downloading prebuilt native Windows ConPTY daemon ($DaemonName)..." -ForegroundColor Cyan
        Invoke-WebRequest -Uri $ReleaseUrl -OutFile $DaemonDest -UseBasicParsing -TimeoutSec 15
        if ((Test-Path $DaemonDest) -and ((Get-Item $DaemonDest).Length -gt 100000)) {
            Write-Host "[OK] Downloaded prebuilt ConPTY daemon -> ags_pkg\bin\$DaemonName" -ForegroundColor Green
            $BuiltGo = $true
        }
    } catch {
        Write-Host "Note: Prebuilt ConPTY binary download deferred until first session launch (or install Go 1.22+ to compile locally)." -ForegroundColor Yellow
    }
}

# 4. Ensure ~/.local/bin is on User PATH
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $UserPath) { $UserPath = "" }
$PathParts = $UserPath -split ";" | Where-Object { $_ -ne "" }
if ($PathParts -notcontains $BinDir) {
    $NewUserPath = if ($UserPath) { "$BinDir;$UserPath" } else { $BinDir }
    [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
    Write-Host "[OK] Added $BinDir to your Windows User PATH." -ForegroundColor Green
}
if (($env:Path -split ";") -notcontains $BinDir) {
    $env:Path = "$BinDir;$env:Path"
}

Write-Host "[OK] Installed ags -> $LauncherCmd" -ForegroundColor Green

$Detected = @()
foreach ($cli in @("agy", "claude", "codex")) {
    if (Get-Command $cli -ErrorAction SilentlyContinue) {
        $Detected += $cli
    }
}
if ($Detected.Count -gt 0) {
    Write-Host "[OK] Detected agent harnesses: $($Detected -join ', ')" -ForegroundColor Green
} else {
    Write-Host "Note: Install at least one supported CLI harness (agy, claude, or codex) to launch sessions." -ForegroundColor Yellow
}

Write-Host "[OK] Ready! Type 'ags' in Windows Terminal or PowerShell to launch Mission Control." -ForegroundColor Cyan

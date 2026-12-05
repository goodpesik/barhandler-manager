<#
.SYNOPSIS
    barhandler-manager installer for Windows.

.DESCRIPTION
    Installs Python 3.11+ via winget if missing, drops the manager
    under %USERPROFILE%\.barhandler-manager, creates a venv, installs
    dependencies, and registers a Scheduled Task that starts the
    service at user logon. Re-running upgrades to the latest release
    without touching config.yaml or printers.json.

    Behavior:
        not installed         -> full install + start
        installed + running   -> no-op (use -Force to upgrade)
        installed + stopped   -> restart the service

    After a successful install, start.ps1 / stop.ps1 / status.ps1
    land in the install dir for manual control alongside the
    Scheduled Task.

.NOTES
    USB driver requirement: ESC/POS printers on Windows need a
    libusb-compatible driver bound to the printer's USB interface.
    Use Zadig (https://zadig.akeo.ie) to install the WinUSB driver
    against your printer's "USB Printing Support" interface - Windows'
    own USBPRINT driver isn't libusb-compatible and pyusb can't reach
    it.

.PARAMETER Force
    Reinstall / upgrade even if the manager is already running.

.PARAMETER Channel
    Release channel to follow: stable or beta. Default: env BHM_CHANNEL,
    then the saved release_channel.txt, then the staged channel.
#>

param([switch]$Force, [string]$Channel = '')

$ErrorActionPreference = 'Stop'

# This file is pure ASCII (scripts/stage_installers.py refuses anything
# else): it is served without BOM and may run as a file, which Windows
# PowerShell 5.1 reads in the ANSI code page. Console output is still set
# to UTF-8 for what external commands (winget, python, pip) print and for
# non-ASCII paths (user name). PowerShell 5.1 ships with $OutputEncoding =
# ASCII and [Console]::OutputEncoding tied to the OEM codepage; chcp covers
# external commands printing into our stream.
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
    & chcp.com 65001 | Out-Null
} catch {
    # Older terminals (legacy conhost on Server Core) can refuse - non-fatal,
    # only non-ASCII paths may then print garbled.
}

$InstallDir   = Join-Path $env:USERPROFILE '.barhandler-manager'
$TaskName     = 'BarhandlerManager'
# The download address and channel are filled in when the release is staged
# (scripts/stage_installers.py). BHM_DOWNLOADS_BASE only moves WHERE files
# come from; what is accepted is still decided by the signature.
$ReleaseDefaultBase    = '@@DOWNLOADS_BASE@@'
$ReleaseDefaultChannel = '@@RELEASE_CHANNEL@@'
$ReleaseBase = if ($env:BHM_DOWNLOADS_BASE) { $env:BHM_DOWNLOADS_BASE } else { $ReleaseDefaultBase }

# Windows PowerShell 5.1 on an older .NET may offer only TLS 1.0/1.1, which
# the download host refuses.
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {}

function Write-Step($msg) { Write-Host "> $msg" -ForegroundColor Cyan }
function Write-Warn($msg) { Write-Host "[!] $msg" -ForegroundColor Yellow }
function Die($msg)        { Write-Host "[x] $msg" -ForegroundColor Red; exit 1 }

# --- verified release download ---------------------------------------
# Rule: nothing downloaded is unpacked or run before the verifier accepted
# the signed manifest AND the file's size and SHA-256 named in it. Files
# come from the immutable releases/<version>/ folder of the verified
# manifest, never from the mutable <channel>/ aliases.

# The release channel to follow; sets $script:ReleaseChannel and
# $script:ReleaseChannelFrom (arg, env, config or default). The first of:
# Requested (-Channel), env BHM_CHANNEL (the manager and update.ps1 pass the
# channel of the manifest they decided on), `release_channel:` in
# Dir\config.yaml, Default (the staged channel). Only stable and beta exist;
# any other name means stable. Copied into update.ps1 as is.
function Resolve-ReleaseChannel {
    param([string]$Requested, [string]$Dir, [string]$Default)
    $want = "$Requested".Trim(); $from = 'arg'
    if (-not $want) { $want = "$env:BHM_CHANNEL".Trim(); $from = 'env' }
    if (-not $want) {
        $from = 'config'
        $cfg = Join-Path $Dir 'config.yaml'
        if (Test-Path $cfg) {
            $line = Get-Content $cfg -Encoding UTF8 | Where-Object { $_ -match '^release_channel:' } | Select-Object -First 1
            if ($line) { $want = ($line -replace '^release_channel:', '' -replace '#.*$', '' -replace "[`"' ]", '').Trim() }
        }
    }
    if (-not $want) { $want = $Default; $from = 'default' }
    $want = "$want".ToLowerInvariant()
    if ($want -ne 'stable' -and $want -ne 'beta') {
        Write-Host "[!] unknown release channel '$want', using stable" -ForegroundColor Yellow
        $want = 'stable'
    }
    $script:ReleaseChannel = $want
    $script:ReleaseChannelFrom = $from
}
Resolve-ReleaseChannel -Requested $Channel -Dir $InstallDir -Default $ReleaseDefaultChannel

# The verifier and the trusted key table, exactly as in src/release_verify.py
# and src/release_keys.py; the staging step puts them in place of the two
# marker lines. Unstaged, the files hold only the marker and every check
# fails (fail closed). Written as UTF-8 without BOM: Python reads them.
function Write-ReleaseVerifier([string]$Dir) {
    $verifier = @'
@@RELEASE_VERIFY_PY@@
'@
    $keys = @'
@@RELEASE_KEYS_PY@@
'@
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText((Join-Path $Dir 'release_verify.py'), $verifier + "`n", $utf8)
    [System.IO.File]::WriteAllText((Join-Path $Dir 'release_keys.py'), $keys + "`n", $utf8)
}

# The file Name of the current release in Dir, only after it passed the
# verifier; $null otherwise (the reason is on the console / in update.log).
# Verify = the verifier command (python, its arguments). Floor = installed
# version or '': an older release is refused, the same one may be reinstalled.
# BHM_MIN_SEQUENCE (set by the manager when it starts an update) = the last
# manifest sequence it accepted: an older signed manifest is refused too, and
# only a manifest signed as a rollback above it may be an older version.
# BHM_EXPECT_MANIFEST_SHA256 (also set by the manager) pins the exact manifest
# it verified: any other manifest bytes are refused before a file is
# downloaded. Unset (a manual run) = no pin.
# Copied into update.ps1 as is, so it uses nothing but its parameters and
# those variables.
function Get-VerifiedRelease {
    param([string[]]$Verify, [string]$Base, [string]$Channel, [string]$Name, [string]$Dir, [string]$Floor)
    # The verifier logs to stderr; under 'Stop' Windows PowerShell 5.1 turns
    # that into a terminating error when the output is redirected.
    $ErrorActionPreference = 'Continue'
    $py = $Verify[0]
    $pyArgs = @($Verify | Select-Object -Skip 1)
    $floorArgs = @('--channel', $Channel)
    if ($Floor) { $floorArgs += @('--not-older-than', $Floor) }
    if ("$env:BHM_MIN_SEQUENCE" -match '^[0-9]{1,18}$') { $floorArgs += @('--min-sequence', "$env:BHM_MIN_SEQUENCE") }
    if ("$env:BHM_EXPECT_MANIFEST_SHA256") { $floorArgs += @('--expect-sha256', "$env:BHM_EXPECT_MANIFEST_SHA256") }
    $manifest = Join-Path $Dir 'manifest.json'
    $sig = Join-Path $Dir 'manifest.json.sig'
    try {
        Invoke-WebRequest -Uri "$Base/$Channel/manifest.json" -OutFile $manifest -UseBasicParsing -TimeoutSec 60
        Invoke-WebRequest -Uri "$Base/$Channel/manifest.json.sig" -OutFile $sig -UseBasicParsing -TimeoutSec 60
    } catch {
        Write-Host "release manifest could not be downloaded from $Base ($($_.Exception.Message))"
        return $null
    }
    $version = & $py @pyArgs --manifest $manifest --sig $sig @floorArgs
    if ($LASTEXITCODE -ne 0) { return $null }
    $version = "$version".Trim()
    $file = Join-Path $Dir $Name
    try {
        Invoke-WebRequest -Uri "$Base/releases/$version/$Name" -OutFile $file -UseBasicParsing -TimeoutSec 1800
    } catch {
        Write-Host "$Name of release $version could not be downloaded ($($_.Exception.Message))"
        return $null
    }
    & $py @pyArgs --manifest $manifest --sig $sig @floorArgs --file $file --name $Name | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Remove-Item $file -Force -ErrorAction SilentlyContinue
        return $null
    }
    return $file
}

function Test-Running {
    try {
        $r = Invoke-WebRequest -Uri 'http://localhost:9999/health' -UseBasicParsing -TimeoutSec 1
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Test-Installed {
    (Test-Path (Join-Path $InstallDir '.venv\Scripts\python.exe')) -and `
    (Test-Path (Join-Path $InstallDir 'main.py'))
}

# --- short-circuit if already installed ------------------------------
if ((Test-Installed) -and (-not $Force)) {
    if (Test-Running) {
        Write-Step "barhandler-manager is already installed and running at http://localhost:9999"
        Write-Step "    -> re-run with -Force to upgrade to the latest release"
        exit 0
    } else {
        Write-Step "installed but not running - starting it"
        Start-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        exit 0
    }
}

# --- ensure Python 3.11+ ---------------------------------------------
function Get-PythonExe {
    foreach ($name in 'python3.11', 'python3.12', 'python3.13', 'python3', 'python') {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        # Skip Microsoft Store app-execution-alias stubs - they live in
        # %LOCALAPPDATA%\Microsoft\WindowsApps and only exist to nag the
        # user to install Python from the Store ("Python was not found...").
        # Invoking them dumps that message to stderr and exits non-zero.
        if ($cmd.Source -like '*\WindowsApps\*') { continue }
        $ver = & $cmd.Source --version 2>$null
        if ($LASTEXITCODE -eq 0 -and $ver -match 'Python 3\.(11|12|13|14)') {
            return $cmd.Source
        }
    }
    return $null
}

$python = Get-PythonExe
if (-not $python) {
    Write-Step "Python 3.11+ not found - installing via winget"
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Die "winget not available. Install Python 3.11+ from python.org and re-run."
    }
    winget install --silent --id Python.Python.3.11 --accept-package-agreements --accept-source-agreements
    # Refresh PATH for current session
    $env:Path = [System.Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [System.Environment]::GetEnvironmentVariable('Path', 'User')
    $python = Get-PythonExe
    if (-not $python) { Die "Python install reported success but no python on PATH" }
}
Write-Step "python: $(& $python --version)"

# --- download latest release zip -------------------------------------
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Set-Location $InstallDir

Write-Step "fetching and verifying the current release"
# The release asset, not the branch archive: it is the published release.
# Its files sit at the archive root, so it is unpacked into its own folder.
# It is unpacked only after the verifier accepted the signed manifest and the
# archive's size and SHA-256.
$Tmp        = New-Item -ItemType Directory -Path (Join-Path $env:TEMP "bhm-$(Get-Random)") -Force
$SrcRoot    = Join-Path $Tmp 'src'
$VerifyDir  = New-Item -ItemType Directory -Path (Join-Path $Tmp 'verify') -Force
Write-ReleaseVerifier $VerifyDir
$Verify = @($python, '-I', (Join-Path $VerifyDir 'release_verify.py'), '--keys', (Join-Path $VerifyDir 'release_keys.py'))
$Floor = ''
$InstalledVersionFile = Join-Path $InstallDir 'VERSION'
if ((Test-Installed) -and (Test-Path $InstalledVersionFile)) { $Floor = (Get-Content $InstalledVersionFile -Raw).Trim() }
$ZipPath = Get-VerifiedRelease -Verify $Verify -Base $ReleaseBase -Channel $ReleaseChannel `
    -Name 'barhandler-manager.zip' -Dir $Tmp -Floor $Floor
if (-not $ZipPath) {
    Remove-Item $Tmp -Recurse -Force -ErrorAction SilentlyContinue
    Die "the release could not be verified (reason above) - nothing was installed or changed"
}
Expand-Archive -Path $ZipPath -DestinationPath $SrcRoot -Force

# Preserve user config across re-installs.
foreach ($keep in 'config.yaml', 'printers.json', 'terminals.json') {
    $src = Join-Path $InstallDir $keep
    if (Test-Path $src) { Copy-Item $src (Join-Path $Tmp "$keep.bak") -Force }
}

# --- stop the running instance before swapping code ------------------
# On an upgrade the old pythonw is still running and holding port 9999.
# If we don't stop it: (a) Copy-Item below can fail on locked modules,
# and (b) the freshly-started task can't bind 9999, exits, and the OLD
# code keeps serving - the update silently does nothing.
#
# Kill the python PROCESS by PID (matched on our own main.py) - NOT
# Stop-ScheduledTask. When the update is triggered from the dashboard
# this very script runs (via update.ps1) as a descendant of the
# manager's Scheduled Task; Stop-ScheduledTask tree-kills the task and
# would take this updater down with it mid-flight.
Write-Step "stopping the running manager before swapping code"
try {
    $procs = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like "*$InstallDir\main.py*" }
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    # PET-971 - the offline service the manager runs (Node, its own name).
    Stop-Process -Name "device-handler-offline" -Force -ErrorAction SilentlyContinue
} catch {}
# Wait for port 9999 to actually free (health stops answering) before we
# start the new one - up to ~15s for uvicorn's graceful shutdown.
foreach ($i in 1..15) {
    if (-not (Test-Running)) { break }
    Start-Sleep -Seconds 1
}

# Copy source over, excluding our venv + user data.
$exclude = @('.venv', 'config.yaml', 'printers.json', 'terminals.json')
Get-ChildItem -Path $SrcRoot | Where-Object { $exclude -notcontains $_.Name } | ForEach-Object {
    Copy-Item -Path $_.FullName -Destination $InstallDir -Recurse -Force
}

# Restore user config.
foreach ($keep in 'config.yaml', 'printers.json', 'terminals.json') {
    $bak = Join-Path $Tmp "$keep.bak"
    if (Test-Path $bak) { Copy-Item $bak (Join-Path $InstallDir $keep) -Force }
}

# Seed the default config.yaml on a fresh install. It's excluded from the
# copy above to protect an existing user config on upgrades, but a
# first-time install has no backup to restore - without this the manager
# crashes at startup with FileNotFoundError: config.yaml and the service
# never comes up. printers.json / terminals.json aren't shipped (the app
# creates them at runtime), so only config.yaml needs seeding.
$cfgDst = Join-Path $InstallDir 'config.yaml'
if (-not (Test-Path $cfgDst)) {
    $cfgSrc = Join-Path $SrcRoot 'config.yaml'
    if (Test-Path $cfgSrc) { Copy-Item $cfgSrc $cfgDst -Force }
}

Remove-Item $Tmp -Recurse -Force

# The channel chosen with -Channel (or the beta installer's own) goes into
# config.yaml as `release_channel:`, for the manager (update check, Update
# button) and update.ps1, before the service starts. A channel that came
# from env (an update run) or config.yaml is left as saved.
if ($ReleaseChannelFrom -eq 'arg' -or ($ReleaseChannelFrom -eq 'default' -and $ReleaseChannel -ne 'stable')) {
    $cfgPath = Join-Path $InstallDir 'config.yaml'
    $cfgLines = @()
    if (Test-Path $cfgPath) { $cfgLines = @(Get-Content $cfgPath -Encoding UTF8 | Where-Object { $_ -notmatch '^release_channel:' }) }
    $cfgLines += "release_channel: $ReleaseChannel"
    [System.IO.File]::WriteAllLines($cfgPath, [string[]]$cfgLines, (New-Object System.Text.UTF8Encoding $false))
    Write-Step "release channel saved: $ReleaseChannel"
}

# --- venv + deps ------------------------------------------------------
$VenvDir = Join-Path $InstallDir '.venv'
if (-not (Test-Path $VenvDir)) {
    Write-Step "creating virtualenv"
    & $python -m venv $VenvDir
}
$VenvPython  = Join-Path $VenvDir 'Scripts\python.exe'
$VenvPythonw = Join-Path $VenvDir 'Scripts\pythonw.exe'
$VenvPip     = Join-Path $VenvDir 'Scripts\pip.exe'

Write-Step "installing Python dependencies"
& $VenvPython -m pip install --upgrade pip | Out-Null
& $VenvPip install -r (Join-Path $InstallDir 'requirements.txt')

# --- scheduled task --------------------------------------------------
Write-Step "registering Scheduled Task '$TaskName' (runs at logon)"
# Run via pythonw.exe (the windowless interpreter): it never allocates a
# console, so closing the terminal that launched the task can't deliver a
# CTRL_CLOSE/CTRL_C event to it. With plain python.exe the server inherited
# the launching console and died with STATUS_CONTROL_C_EXIT (0xC000013A)
# when the terminal was closed.
$Action  = New-ScheduledTaskAction `
    -Execute $VenvPythonw `
    -Argument "$InstallDir\main.py" `
    -WorkingDirectory $InstallDir
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
# Resilience: if the server ever exits, restart it (up to 3 times, 1 min
# apart) instead of staying down until the next logon.
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -DontStopOnIdleEnd `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 365)
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive

# Stop the task first - a *running* task can't be unregistered, and then
# Register below hits 0x800700b7 (ERROR_ALREADY_EXISTS) on upgrade. Both the
# Stop and Unregister are best-effort; -Force on Register is the real
# guarantee that an existing task is overwritten rather than erroring.
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName

# --- helper scripts --------------------------------------------------
$StartPs1 = @"
# Start barhandler-manager (or report that it's already running).
try {
    `$r = Invoke-WebRequest -Uri 'http://localhost:9999/health' -UseBasicParsing -TimeoutSec 1
    if (`$r.StatusCode -eq 200) {
        Write-Host '[ok] already running at http://localhost:9999' -ForegroundColor Green
        exit 0
    }
} catch {}
Write-Host '> starting Handler Device Manager' -ForegroundColor Cyan
Start-ScheduledTask -TaskName '$TaskName'
Start-Sleep -Seconds 2
try {
    `$r = Invoke-WebRequest -Uri 'http://localhost:9999/health' -UseBasicParsing -TimeoutSec 2
    Write-Host '[ok] running at http://localhost:9999' -ForegroundColor Green
} catch {
    Write-Host '[!] didn''t answer within 2s' -ForegroundColor Yellow
}
"@
$StopPs1 = @"
Write-Host '> stopping Handler Device Manager' -ForegroundColor Cyan
Stop-ScheduledTask -TaskName '$TaskName'
"@
$StatusPs1 = @"
try {
    `$r = Invoke-WebRequest -Uri 'http://localhost:9999/health' -UseBasicParsing -TimeoutSec 1
    `$r.Content
    Write-Host '`n[ok] running' -ForegroundColor Green
} catch {
    Write-Host '[x] not reachable on http://localhost:9999' -ForegroundColor Red
}
"@
# update.ps1: downloads install.ps1, verifies it with THIS install's own
# verifier (src\release_verify.py + src\release_keys.py) and only then runs
# the verified text with -Force. Single-quoted template + tokens: nothing in
# it is expanded here except the values put in below.
$UpdatePs1 = @'
# Update barhandler-manager to the current release: download install.ps1,
# verify it against the signed manifest with the verifier of this install,
# and only then run it with -Force (config.yaml, printers.json,
# terminals.json are kept). Generated by the installer.
$ErrorActionPreference = 'Stop'
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {}
$InstallDir = '__INSTALL_DIR__'
$ReleaseBase = if ($env:BHM_DOWNLOADS_BASE) { $env:BHM_DOWNLOADS_BASE } else { '__RELEASE_BASE__' }
__RESOLVE_RELEASE_CHANNEL__
# The manager passes the channel of the manifest it decided on in
# BHM_CHANNEL; a manual run reads config.yaml, then the channel this helper
# was written for.
Resolve-ReleaseChannel -Requested '' -Dir $InstallDir -Default '__RELEASE_CHANNEL__'
__GET_VERIFIED_RELEASE__
$Verify = @((Join-Path $InstallDir '.venv\Scripts\python.exe'), '-I', (Join-Path $InstallDir 'src\release_verify.py'))
$Floor = ''
$versionFile = Join-Path $InstallDir 'VERSION'
if (Test-Path $versionFile) { $Floor = (Get-Content $versionFile -Raw).Trim() }
$Tmp = New-Item -ItemType Directory -Path (Join-Path $env:TEMP "bhm-update-$(Get-Random)") -Force
$file = Get-VerifiedRelease -Verify $Verify -Base $ReleaseBase -Channel $ReleaseChannel `
    -Name 'install.ps1' -Dir $Tmp -Floor $Floor
if (-not $file) {
    Remove-Item $Tmp -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host '[x] update: no verified installer (reason above) - nothing changed' -ForegroundColor Red
    exit 1
}
# Run the verified bytes as UTF-8 text, the same expression the manager
# uses (_ps_run_as_utf8 in src/routes/system.py): as a file without BOM,
# Windows PowerShell 5.1 would read it in the ANSI code page.
$code = [System.Text.Encoding]::UTF8.GetString([System.IO.File]::ReadAllBytes($file)).TrimStart([char]0xFEFF)
Remove-Item $Tmp -Recurse -Force -ErrorAction SilentlyContinue
$env:BHM_CHANNEL = $ReleaseChannel
& ([scriptblock]::Create($code)) -Force
'@
$GetVerifiedReleaseText = "function Get-VerifiedRelease {`n" + ${function:Get-VerifiedRelease}.ToString() + "`n}"
$ResolveReleaseChannelText = "function Resolve-ReleaseChannel {`n" + ${function:Resolve-ReleaseChannel}.ToString() + "`n}"
$UpdatePs1 = $UpdatePs1.Replace('__INSTALL_DIR__', $InstallDir.Replace("'", "''"))
$UpdatePs1 = $UpdatePs1.Replace('__RELEASE_CHANNEL__', $ReleaseChannel)
$UpdatePs1 = $UpdatePs1.Replace('__RELEASE_BASE__', $ReleaseDefaultBase)
$UpdatePs1 = $UpdatePs1.Replace('__GET_VERIFIED_RELEASE__', $GetVerifiedReleaseText)
$UpdatePs1 = $UpdatePs1.Replace('__RESOLVE_RELEASE_CHANNEL__', $ResolveReleaseChannelText)

# Write the .ps1 helpers as UTF-8 *with BOM*. Their text is ASCII, but the
# install path put into them may not be (user name); Windows PowerShell 5.1
# reads a BOM-less script using the system ANSI codepage (cp1251/cp1252),
# which mangles those bytes when the .cmd wrappers launch them via
# `powershell -File`. The BOM forces the parser to treat them as UTF-8. (`Set-Content
# -Encoding UTF8` emits a BOM on PS 5.1.)
Set-Content -Path (Join-Path $InstallDir 'start.ps1')  -Value $StartPs1  -Encoding UTF8
Set-Content -Path (Join-Path $InstallDir 'stop.ps1')   -Value $StopPs1   -Encoding UTF8
Set-Content -Path (Join-Path $InstallDir 'status.ps1') -Value $StatusPs1 -Encoding UTF8
Set-Content -Path (Join-Path $InstallDir 'update.ps1') -Value $UpdatePs1 -Encoding UTF8

# .cmd wrappers so double-click works without changing execution policy.
# Keep these ASCII (no BOM) - a UTF-8 BOM at the top of a .cmd makes
# cmd.exe choke on the first `@powershell` line.
Set-Content -Path (Join-Path $InstallDir 'start.cmd') -Value "@powershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0start.ps1`"" -Encoding Ascii
Set-Content -Path (Join-Path $InstallDir 'stop.cmd')  -Value "@powershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0stop.ps1`"" -Encoding Ascii
Set-Content -Path (Join-Path $InstallDir 'status.cmd') -Value "@powershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0status.ps1`"" -Encoding Ascii
Set-Content -Path (Join-Path $InstallDir 'update.cmd') -Value "@powershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0update.ps1`"" -Encoding Ascii

# --- smoke test -------------------------------------------------------
# Cold start imports fastapi/uvicorn/pydantic/zeroconf/aiohttp before the
# port opens - that's well over 3s on a fresh box, so a single 3s check
# false-alarms on a perfectly good install. Poll up to ~30s instead.
#
# Match the running version against the VERSION file we just copied in.
# A plain "did /health answer 200" check is a false pass on upgrades: a
# stale pythonw that outlived its kill can answer a few requests with the
# OLD version and trick us into declaring success while the new code
# never bound the port.
$ExpectedVersion = ''
$verFile = Join-Path $InstallDir 'VERSION'
if (Test-Path $verFile) { $ExpectedVersion = (Get-Content $verFile -Raw).Trim() }

function Test-RunningVersion($expected) {
    try {
        $r = Invoke-WebRequest -Uri 'http://localhost:9999/health' -UseBasicParsing -TimeoutSec 1
        if ($r.StatusCode -ne 200) { return $false }
        if (-not $expected) { return $true }
        return ($r.Content -match ('"version"\s*:\s*"' + [regex]::Escape($expected) + '"'))
    } catch { return $false }
}

$up = $false
foreach ($i in 1..30) {
    if (Test-RunningVersion $ExpectedVersion) { $up = $true; break }
    Start-Sleep -Seconds 1
}
if ($up) {
    Write-Step "[ok] manager v$ExpectedVersion is up at http://localhost:9999"
} else {
    Write-Warn "manager didn't come up on v$ExpectedVersion within 30s - check $InstallDir\bhm.log"
}

Write-Host @"

+--------------------------------------------------------------+
|  Installed under: $InstallDir
|  Helpers (double-click .cmd or run .ps1):
|   $InstallDir\start.cmd
|   $InstallDir\stop.cmd
|   $InstallDir\status.cmd
|   $InstallDir\update.cmd    <- fetches the latest release
|
|  USB driver:
|   ESC/POS USB printers need libusb-compatible drivers on
|   Windows. Use Zadig (https://zadig.akeo.ie) to bind WinUSB
|   to your printer's 'USB Printing Support' interface - the
|   stock USBPRINT driver isn't libusb-compatible.
|
|  Next steps:
|   1. Open your POS web app
|   2. Settings -> Integrations -> "Use device manager" -> toggle ON
|   3. Click "Discover printers"
+--------------------------------------------------------------+
"@

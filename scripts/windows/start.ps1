<#
.SYNOPSIS
Starts the Sales Engine on this Windows PC and opens its dashboard.

.DESCRIPTION
Double-click "Start Sales Engine.cmd" in the engine folder: it runs this script. The first start sets up a
private Python environment for the engine (the .venv folder) and the settings file (.env) and takes a few
minutes; later starts take seconds. The engine listens on this PC only (127.0.0.1), so this PC needs no
access key. Keep its window open while you use the dashboard; closing the window stops the engine.

Works in Windows PowerShell 5.1 and PowerShell 7. It never prints or creates an access key (API_TOKEN).

.PARAMETER AllowDashboard
The https address of a dashboard hosted elsewhere (for example https://my-project.pages.dev) that may use the
engine on this PC. It is added to CORS_ORIGINS in .env; the addresses already there are kept.

.PARAMETER Port
The port on this PC (default 8000). The links the engine makes (preview sites, pairing) then use this port too,
unless PUBLIC_BASE_URL in .env names another address.

.PARAMETER NoBrowser
Start without opening the browser.

.EXAMPLE
.\"Start Sales Engine.cmd" -AllowDashboard https://my-project.pages.dev

Run from a Command Prompt or PowerShell window opened in the engine folder (in File Explorer, right-click the
folder and choose Open in Terminal).
#>
[CmdletBinding()]
param(
    [string]$AllowDashboard = '',
    [ValidateRange(1024, 65535)]
    [int]$Port = 8000,
    [switch]$NoBrowser
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$MinPython = [version]'3.12'
$PythonDownloadUrl = 'https://www.python.org/downloads/'

# ------------------------------------------------------------------------------------------------ messages
function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "==> $Text" -ForegroundColor Cyan
}

function Write-Info([string]$Text) {
    Write-Host "    $Text"
}

function Write-Note([string]$Text) {
    Write-Host "    $Text" -ForegroundColor Yellow
}

function Stop-Start([string[]]$Lines) {
    Write-Host ''
    Write-Host 'The Sales Engine could not start.' -ForegroundColor Red
    foreach ($line in $Lines) {
        Write-Host "    $line" -ForegroundColor Red
    }
    exit 1
}

function Open-Address([string]$Url) {
    $info = New-Object System.Diagnostics.ProcessStartInfo($Url)
    $info.UseShellExecute = $true
    [void][System.Diagnostics.Process]::Start($info)
}

# ------------------------------------------------------------------------------------------------ the engine on this PC
function Test-PortOpen([int]$PortNumber) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync('127.0.0.1', $PortNumber)
        return ($task.Wait(1500) -and $client.Connected)
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

# 'engine' (the Sales Engine answers, Healthy says whether its database is fine), 'other' (another program
# uses the port) or 'none' (nothing listens).
function Get-EngineState([int]$PortNumber) {
    $state = @{ Kind = 'none'; Healthy = $false }
    $request = [System.Net.HttpWebRequest]::Create("http://127.0.0.1:$PortNumber/api/health")
    $request.Timeout = 3000
    $request.ReadWriteTimeout = 3000
    $request.Proxy = $null
    $request.Accept = 'application/json'
    $response = $null
    try {
        $response = $request.GetResponse()
    } catch {
        $err = $_.Exception
        while ($null -ne $err -and -not ($err -is [System.Net.WebException])) {
            $err = $err.InnerException
        }
        if ($null -ne $err) {
            $response = $err.Response
        }
    }
    if ($null -eq $response) {
        if (Test-PortOpen $PortNumber) {
            $state.Kind = 'other'
        }
        return $state
    }
    $body = ''
    $status = 0
    try {
        $status = [int]$response.StatusCode
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        $body = $reader.ReadToEnd()
        $reader.Close()
    } catch {
        $body = ''
    } finally {
        $response.Close()
    }
    $json = $null
    try {
        $json = $body | ConvertFrom-Json
    } catch {
        $json = $null
    }
    $isEngine = $false
    if ($null -ne $json) {
        $props = $json.PSObject.Properties
        $isEngine = ($null -ne $props['ok'] -and $null -ne $props['queue'] -and $null -ne $props['version'])
    }
    if ($isEngine) {
        $state.Kind = 'engine'
        $state.Healthy = ($status -eq 200 -and $json.ok -eq $true)
    } else {
        $state.Kind = 'other'
    }
    return $state
}

# ------------------------------------------------------------------------------------------------ Python
# The version of a Python interpreter, or $null when it does not run.
function Get-PythonVersion([string]$Exe, [string[]]$PreArgs) {
    $ErrorActionPreference = 'Continue'
    $out = $null
    try {
        $out = & $Exe @PreArgs -c 'import sys; print(sys.version_info[0], sys.version_info[1], sys.version_info[2])' 2>$null
    } catch {
        return $null
    }
    if ($LASTEXITCODE -ne 0 -or $null -eq $out) {
        return $null
    }
    $text = "$(@($out)[0])".Trim()
    if ($text -match '^(\d+) (\d+) (\d+)$') {
        return [version]("{0}.{1}.{2}" -f $Matches[1], $Matches[2], $Matches[3])
    }
    return $null
}

# The best Python 3.12+ on this PC: 3.12 itself first (what the engine is tested with), then any newer one.
function Find-Python {
    $candidates = New-Object System.Collections.Generic.List[object]
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $candidates.Add(@{ Exe = 'py'; PreArgs = @('-3.12'); Label = 'py -3.12' })
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $candidates.Add(@{ Exe = 'python'; PreArgs = @(); Label = 'python' })
    }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $candidates.Add(@{ Exe = 'py'; PreArgs = @('-3'); Label = 'py -3' })
    }
    $folders = @()
    if ($env:LOCALAPPDATA) { $folders += (Join-Path $env:LOCALAPPDATA 'Programs\Python') }
    if ($env:ProgramFiles) { $folders += $env:ProgramFiles }
    foreach ($folder in $folders) {
        if (Test-Path -LiteralPath $folder) {
            $found = @(Get-ChildItem -LiteralPath $folder -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending)
            foreach ($dir in $found) {
                $exe = Join-Path $dir.FullName 'python.exe'
                if (Test-Path -LiteralPath $exe) {
                    $candidates.Add(@{ Exe = $exe; PreArgs = @(); Label = $exe })
                }
            }
        }
    }
    $newer = $null
    foreach ($candidate in $candidates) {
        $version = Get-PythonVersion $candidate.Exe $candidate.PreArgs
        if ($null -eq $version -or $version -lt $MinPython) {
            continue
        }
        $candidate.Version = $version
        if ($version.Major -eq 3 -and $version.Minor -eq 12) {
            return $candidate
        }
        if ($null -eq $newer) {
            $newer = $candidate
        }
    }
    return $newer
}

# ------------------------------------------------------------------------------------------------ files
function Get-RequirementsHash([string[]]$Paths) {
    $stream = New-Object System.IO.MemoryStream
    try {
        foreach ($path in $Paths) {
            $bytes = [System.IO.File]::ReadAllBytes($path)
            $stream.Write($bytes, 0, $bytes.Length)
        }
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $digest = $sha.ComputeHash($stream.ToArray())
        } finally {
            $sha.Dispose()
        }
    } finally {
        $stream.Dispose()
    }
    return (($digest | ForEach-Object { $_.ToString('x2') }) -join '')
}

function Read-SavedHash([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) {
        return ''
    }
    return ([System.IO.File]::ReadAllText($Path)).Trim()
}

# An exact https origin (https://host[:port], no path), lowercase, or $null.
function ConvertTo-Origin([string]$Text) {
    $value = $Text.Trim().TrimEnd('/')
    if ($value -notmatch '^https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?$') {
        return $null
    }
    return $value.ToLowerInvariant()
}

# Adds Origin to CORS_ORIGINS in the settings file, keeping the others. $true when the file changed.
# The file is rewritten through a temporary file in the same folder, so an interruption cannot truncate it.
function Add-DashboardOrigin([string]$EnvPath, [string]$Origin) {
    $envText = [System.IO.File]::ReadAllText($EnvPath)
    $newline = "`n"
    if ($envText.Contains("`r`n")) {
        $newline = "`r`n"
    }
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($line in ($envText -split "`r?`n")) {
        $lines.Add($line)
    }
    $pattern = '^\s*(export\s+)?CORS_ORIGINS\s*='
    $index = -1
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match $pattern) {
            $index = $i
        }
    }
    $origins = New-Object System.Collections.Generic.List[string]
    if ($index -ge 0) {
        $value = ($lines[$index] -replace $pattern, '').Trim()
        if ($value -match '^"([^"]*)"') {
            $value = $Matches[1]
        } elseif ($value -match "^'([^']*)'") {
            $value = $Matches[1]
        } else {
            $value = ($value -split '\s#', 2)[0]
        }
        foreach ($part in $value.Split(',')) {
            $item = $part.Trim().TrimEnd('/')
            if ($item -ne '') {
                $origins.Add($item)
            }
        }
    }
    foreach ($item in $origins) {
        if ($item -ieq $Origin) {
            return $false
        }
    }
    $origins.Add($Origin)
    $assignment = 'CORS_ORIGINS=' + ($origins -join ',')
    if ($index -ge 0) {
        $lines[$index] = $assignment
    } elseif ($lines.Count -gt 0 -and $lines[$lines.Count - 1] -eq '') {
        $lines.Insert($lines.Count - 1, $assignment)
    } else {
        $lines.Add($assignment)
    }
    $temp = "$EnvPath.wse-tmp"
    [System.IO.File]::WriteAllText($temp, ($lines -join $newline), (New-Object System.Text.UTF8Encoding($false)))
    [System.IO.File]::Replace($temp, $EnvPath, [NullString]::Value)
    return $true
}

# True when the settings file sets an access key (the value itself is never read out or shown).
function Test-AccessKeySet([string]$EnvPath) {
    foreach ($line in [System.IO.File]::ReadAllLines($EnvPath)) {
        if ($line -match '^\s*(export\s+)?API_TOKEN\s*=\s*([^\s#].*)?$') {
            $value = "$($Matches[2])".Trim().Trim('"').Trim("'")
            if ($value -ne '') {
                return $true
            }
        }
    }
    return $false
}

# The value of the last NAME= line in the settings file, unquoted ('' when unset). Only for addresses.
function Get-SettingValue([string]$EnvPath, [string]$Name) {
    $result = ''
    $pattern = '^\s*(export\s+)?' + [regex]::Escape($Name) + '\s*=(.*)$'
    foreach ($line in [System.IO.File]::ReadAllLines($EnvPath)) {
        if ($line -match $pattern) {
            $value = $Matches[2].Trim()
            if ($value -match '^"([^"]*)"') {
                $value = $Matches[1]
            } elseif ($value -match "^'([^']*)'") {
                $value = $Matches[1]
            } else {
                $value = ($value -split '\s#', 2)[0]
            }
            $result = $value.Trim()
        }
    }
    return $result
}

# True for the engine's built-in address on port 8000: empty, http://localhost:8000 or http://127.0.0.1:8000
# (with or without a trailing slash, any letter case).
function Test-DefaultBaseUrl([string]$Value) {
    $text = $Value.Trim().TrimEnd('/').ToLowerInvariant()
    return ($text -eq '' -or $text -eq 'http://localhost:8000' -or $text -eq 'http://127.0.0.1:8000')
}

# ------------------------------------------------------------------------------------------------ start
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$LocalUrl = "http://localhost:$Port/"
$HealthUrl = "http://127.0.0.1:$Port/api/health"
$OtherPort = 8010
if ($Port -eq 8010) {
    $OtherPort = 8020
}
$VenvDir = Join-Path $Root '.venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
$HashFile = Join-Path $VenvDir '.wse-requirements.sha256'
$EnvFile = Join-Path $Root '.env'
$EnvExample = Join-Path $Root '.env.example'
$Requirements = @((Join-Path $Root 'requirements.txt'), (Join-Path $Root 'requirements-app.txt'))

Write-Host ''
Write-Host 'Sales Engine for Windows' -ForegroundColor Cyan
Write-Host "Folder: $Root"

foreach ($required in @('api\main.py', 'requirements.txt', 'requirements-app.txt')) {
    if (-not (Test-Path -LiteralPath (Join-Path $Root $required))) {
        Stop-Start @("This script must stay in the engine folder (scripts\windows inside it); $required is missing.",
            'Download the engine again and unzip the whole folder before starting it.')
    }
}
if ($Root -match '\\OneDrive') {
    Write-Note 'This folder is inside OneDrive, which will upload the engine''s thousands of small files.'
    Write-Note 'It works, but a folder outside OneDrive (for example C:\SalesEngine) is faster.'
}

$Origin = $null
if ($AllowDashboard -ne '') {
    $Origin = ConvertTo-Origin $AllowDashboard
    if ($null -eq $Origin) {
        Stop-Start @("-AllowDashboard needs the dashboard's https address, such as https://my-project.pages.dev",
            '(https only, without a path).')
    }
}

$Engine = Get-EngineState $Port

# Settings file: created from the example once, never overwritten.
Write-Step 'Settings file (.env)'
if (Test-Path -LiteralPath $EnvFile) {
    Write-Info 'Found; keeping your settings.'
} elseif (Test-Path -LiteralPath $EnvExample) {
    [System.IO.File]::Copy($EnvExample, $EnvFile, $false)
    Write-Info 'Created from .env.example (practice mode: nothing is sent to anyone).'
} else {
    Write-Note '.env.example is missing; the engine starts with its built-in safe defaults.'
}

$OriginAdded = $false
if ($null -ne $Origin) {
    if (-not (Test-Path -LiteralPath $EnvFile)) {
        [System.IO.File]::WriteAllText($EnvFile, '', (New-Object System.Text.UTF8Encoding($false)))
    }
    $OriginAdded = Add-DashboardOrigin $EnvFile $Origin
    if ($OriginAdded) {
        Write-Info "The dashboard at $Origin may now use this engine (added to CORS_ORIGINS)."
    } else {
        Write-Info "The dashboard at $Origin was already allowed."
    }
}
$AccessKeySet = $false
if (Test-Path -LiteralPath $EnvFile) {
    $AccessKeySet = Test-AccessKeySet $EnvFile
}

if ($Engine.Kind -eq 'engine') {
    Write-Step "The engine is already running at $LocalUrl"
    if (-not $Engine.Healthy) {
        Write-Note 'It reports a problem with its database: look at the engine''s own window for the message.'
    }
    if ($OriginAdded) {
        Write-Note 'Restart it to apply the new dashboard address: close the engine''s window (or press Ctrl+C in it),'
        Write-Note 'then start it again.'
    }
    $saved = Read-SavedHash $HashFile
    if ($saved -ne '' -and $saved -ne (Get-RequirementsHash $Requirements)) {
        Write-Note 'This version needs updated components: close the engine''s window and start again to install them.'
    }
    if ($NoBrowser) {
        Write-Info "Open $LocalUrl in your browser."
    } else {
        Write-Info 'Opening the dashboard in your browser.'
        Open-Address $LocalUrl
    }
    exit 0
}
if ($Engine.Kind -eq 'other') {
    Stop-Start @("Another program on this PC is already using port $Port.",
        'Close that program, or start the engine on another port: open a Command Prompt or PowerShell window in',
        'this folder (in File Explorer, right-click the folder and choose Open in Terminal) and run:',
        "    .\`"Start Sales Engine.cmd`" -Port $OtherPort")
}

# Python and the engine's own environment (.venv).
Write-Step 'Python'
$VenvVersion = $null
if (Test-Path -LiteralPath $VenvPython) {
    $VenvVersion = Get-PythonVersion $VenvPython @()
}
if ($null -ne $VenvVersion -and $VenvVersion -ge $MinPython) {
    Write-Info "Using the engine's environment (.venv, Python $VenvVersion)."
} else {
    $Python = Find-Python
    if ($null -eq $Python) {
        $lines = @("Python $MinPython or newer is needed and was not found on this PC.",
            "1. Download Python 3.12 from $PythonDownloadUrl (Windows installer, 64-bit) and run it.",
            '2. In the installer, tick "Add python.exe to PATH", then click "Install Now".',
            '3. Double-click "Start Sales Engine" again.')
        if (-not $NoBrowser) {
            Open-Address $PythonDownloadUrl
            $lines += 'The Python download page has been opened in your browser.'
        }
        Stop-Start $lines
    }
    Write-Info "Found Python $($Python.Version) ($($Python.Label))."
    $venvArgs = @('-m', 'venv')
    if (Test-Path -LiteralPath $VenvDir) {
        Write-Note "The engine's environment (.venv) does not work with this Python any more; rebuilding it."
        $venvArgs += '--clear'
    } else {
        Write-Info "Creating the engine's own Python environment (.venv)."
    }
    $venvArgs = @($Python.PreArgs) + $venvArgs + @($VenvDir)
    # Native programs report through exit codes; their warnings on stderr must not stop this script.
    $ErrorActionPreference = 'Continue'
    & $Python.Exe @venvArgs
    $venvCode = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($venvCode -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) {
        Stop-Start @('Creating the .venv folder failed (see the message above).',
            'Check that this folder is not read-only, then start again.')
    }
    $VenvVersion = Get-PythonVersion $VenvPython @()
}

# Components: installed again only when requirements.txt or requirements-app.txt changed.
Write-Step 'Components'
$Wanted = Get-RequirementsHash $Requirements
if ((Read-SavedHash $HashFile) -eq $Wanted) {
    Write-Info 'Up to date.'
} else {
    Write-Info 'Installing the engine''s components. The first time this takes a few minutes and needs internet.'
    $ErrorActionPreference = 'Continue'
    & $VenvPython -m pip install --disable-pip-version-check --no-input -r $Requirements[0] -r $Requirements[1]
    $pipCode = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($pipCode -ne 0) {
        $lines = @('Installing the components failed (see the messages above).',
            'Check your internet connection, then start again.')
        if ($null -ne $VenvVersion -and ($VenvVersion.Major -ne 3 -or $VenvVersion.Minor -ne 12)) {
            $lines += "This PC uses Python $VenvVersion; if it keeps failing, install Python 3.12 from $PythonDownloadUrl,"
            $lines += 'delete the .venv folder in the engine folder, and start again.'
        }
        Stop-Start $lines
    }
    [System.IO.File]::WriteAllText($HashFile, $Wanted, (New-Object System.Text.ASCIIEncoding))
    Write-Info 'Components installed.'
}

# Another window may have started the engine while this one was installing.
$Engine = Get-EngineState $Port
if ($Engine.Kind -eq 'engine') {
    Write-Step "The engine is already running at $LocalUrl"
    if (-not $NoBrowser) {
        Open-Address $LocalUrl
    }
    exit 0
}
if ($Engine.Kind -eq 'other') {
    Stop-Start @("Another program on this PC is already using port $Port.",
        'Close that program, or start the engine on another port: open a Command Prompt or PowerShell window in',
        'this folder (in File Explorer, right-click the folder and choose Open in Terminal) and run:',
        "    .\`"Start Sales Engine.cmd`" -Port $OtherPort")
}

# The links the engine makes (preview sites, pairing) start with PUBLIC_BASE_URL. On another port, the built-in
# address (port 8000) would lead to whatever else uses port 8000, so this run uses this port instead. Only when
# neither this window's environment nor .env sets another address; .env itself is not changed, so a later start
# without -Port is right too. An address saved on the dashboard still wins, and PREVIEW_BASE_URL follows by itself.
$BaseUrlForPort = $false
if ($Port -ne 8000 -and [string]::IsNullOrEmpty($env:PUBLIC_BASE_URL)) {
    $configuredBaseUrl = ''
    if (Test-Path -LiteralPath $EnvFile) {
        $configuredBaseUrl = Get-SettingValue $EnvFile 'PUBLIC_BASE_URL'
    }
    if (Test-DefaultBaseUrl $configuredBaseUrl) {
        $env:PUBLIC_BASE_URL = "http://localhost:$Port"
        $BaseUrlForPort = $true
    }
}

Write-Step "Starting the engine at $LocalUrl (this PC only)"
Write-Info 'Keep this window open while you use the dashboard. To stop the engine, close this window or press Ctrl+C.'
if ($BaseUrlForPort) {
    Write-Info "The links the engine makes (preview sites, pairing) use http://localhost:$Port for this run."
    if ([string]::IsNullOrEmpty($env:PREVIEW_BASE_URL) -and (Test-Path -LiteralPath $EnvFile) -and
            ((Get-SettingValue $EnvFile 'PREVIEW_BASE_URL') -match '^https?://(localhost|127\.0\.0\.1):8000(/|$)')) {
        Write-Note "PREVIEW_BASE_URL in .env names port 8000, so preview links still use it; empty that line to follow"
        Write-Note "port $Port."
    }
}
if ($AccessKeySet) {
    Write-Note 'An access key (API_TOKEN) is set in .env, so the dashboard will ask this browser to connect.'
    Write-Note 'Get a one-time pairing code from a second window in this folder:  .venv\Scripts\python.exe -m wse.app.cli pair'
    Write-Note "and type the code itself on the connect screen at $LocalUrl"
    if ($BaseUrlForPort) {
        Write-Note "(the links that command prints use port 8000, not port ${Port}: type the code instead)."
    }
}

# A background watcher announces the engine (and opens the browser) once it answers; the engine itself runs in
# this window, so its messages stay visible and closing the window stops it.
$Watcher = [PowerShell]::Create()
[void]$Watcher.AddScript({
    param([string]$Health, [string]$Url, [bool]$OpenBrowser)
    $deadline = (Get-Date).AddMinutes(3)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 700
        try {
            $request = [System.Net.HttpWebRequest]::Create($Health)
            $request.Timeout = 2000
            $request.Proxy = $null
            $response = $request.GetResponse()
            $response.Close()
        } catch {
            continue
        }
        [Console]::WriteLine('')
        [Console]::WriteLine("==> The engine is running. Your dashboard: $Url")
        [Console]::WriteLine('    Keep this window open while you use it.')
        if ($OpenBrowser) {
            $info = New-Object System.Diagnostics.ProcessStartInfo($Url)
            $info.UseShellExecute = $true
            [void][System.Diagnostics.Process]::Start($info)
        }
        return
    }
    [Console]::WriteLine('')
    [Console]::WriteLine('==> The engine has not answered after 3 minutes. Read the messages above for the reason.')
}).AddArgument($HealthUrl).AddArgument($LocalUrl).AddArgument(-not $NoBrowser)
$WatcherRun = $Watcher.BeginInvoke()

$ExitCode = 0
Push-Location -LiteralPath $Root
try {
    $ErrorActionPreference = 'Continue'
    & $VenvPython -m uvicorn api.main:app --host 127.0.0.1 --port $Port --no-access-log
    $ExitCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = 'Stop'
    Pop-Location
    if (-not $WatcherRun.IsCompleted) {
        $Watcher.Stop()
    }
    $Watcher.Dispose()
}
if ($ExitCode -ne 0) {
    Stop-Start @("The engine stopped with exit code $ExitCode. Read the messages above for the reason.")
}
Write-Host ''
Write-Host 'The engine has stopped.'
exit 0

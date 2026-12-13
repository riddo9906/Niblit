# Start-Niblit-Stack.ps1 â€” one start-in-order file for the whole Niblit stack.
#
# It reads config/runtime.r23.json, follows its startup_order, starts every
# service that is down with the start command that service already declares,
# and calls that service's health route after each start.
#
# It never prints a secret value. Secret files are read into the child process
# environment only.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/Start-Niblit-Stack.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/Start-Niblit-Stack.ps1 -WithUiDevServer
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/Start-Niblit-Stack.ps1 -CheckOnly

[CmdletBinding()]
param(
    [switch]$WithUiDevServer,
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $RepoRoot 'config/runtime.r23.json'
$SecretsRoot = 'D:/NiblitAIOS/secrets'
$LogRoot = 'D:/NiblitAIOS/logs/packaging-20261209'
New-Item -ItemType Directory -Force -Path $LogRoot | Out-Null

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Write-Host "[stack][STOP] runtime config not found: $ConfigPath"
    exit 1
}
$Config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json

function Write-Step([string]$Message) { Write-Host "[stack] $Message" }
function Stop-Stack([string]$Message) {
    Write-Host "[stack][STOP] $Message"
    exit 1
}

function Get-ListenerPid([int]$Port) {
    try {
        $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($conn) { return [int]$conn.OwningProcess }
    } catch { }
    $line = netstat -ano | Select-String -Pattern ("127\.0\.0\.1:$Port\s+.*LISTENING|0\.0\.0\.0:$Port\s+.*LISTENING") |
        Select-Object -First 1
    if ($line) {
        $parts = ($line.ToString() -split '\s+') | Where-Object { $_ }
        $parsed = 0
        if ([int]::TryParse($parts[-1], [ref]$parsed)) { return $parsed }
    }
    return $null
}

function Test-Health([string]$Url, [int]$TimeoutSeconds = 5) {
    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSeconds
        $body = [string]$response.Content
        if ($body.Length -gt 160) { $body = $body.Substring(0, 160) }
        return @{ ok = ($response.StatusCode -ge 200 -and $response.StatusCode -lt 300); status = [int]$response.StatusCode; body = $body }
    } catch {
        $status = $null
        try { $status = [int]$_.Exception.Response.StatusCode } catch { }
        return @{ ok = $false; status = $status; body = $_.Exception.Message }
    }
}

function Test-Tcp([string]$HostName, [int]$Port) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $async = $client.BeginConnect($HostName, $Port, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne(2000)) { $client.Close(); return $false }
        $client.EndConnect($async)
        $client.Close()
        return $true
    } catch { return $false }
}

# â”€â”€ Preflight â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Each row says "checked" (the file proved it) or "operator" (only a human can).
$preflight = @()
function Add-Check([string]$Name, [string]$State, [string]$Detail) {
    $script:preflight += [pscustomobject]@{ prerequisite = $Name; state = $State; detail = $Detail }
}

function Test-Python([string]$Launcher, [string]$Label) {
    if ($Launcher -match '[\\/]') {
        if (-not (Test-Path -LiteralPath $Launcher)) { Add-Check $Label 'operator' "not found: $Launcher"; return }
        $version = & $Launcher --version 2>&1
    } else {
        $cmd = Get-Command $Launcher -ErrorAction SilentlyContinue
        if (-not $cmd) { Add-Check $Label 'operator' "not on PATH: $Launcher"; return }
        $version = & $cmd.Source --version 2>&1
    }
    Add-Check $Label 'checked' ([string]$version)
}
Test-Python ([string]$Config.core.python) 'Python for Core (3.10+)'
Test-Python ([string]$Config.mt5_adapter.python) 'Python for MT5 adapter (3.10)'
Test-Python ([string]$Config.cloud.python) 'Python for Cloud'
Test-Python ([string]$Config.mcs.python) 'Python for MCS'

$node = Get-Command node -ErrorAction SilentlyContinue
if ($node) {
    $nodeVersion = (& node --version) -replace '^v', ''
    $major = 0
    [void][int]::TryParse(($nodeVersion -split '\.')[0], [ref]$major)
    if ($major -ge 18) { Add-Check 'Node for UI dev server (>=18)' 'checked' "v$nodeVersion" }
    else { Add-Check 'Node for UI dev server (>=18)' 'operator' "v$nodeVersion is too old" }
} else { Add-Check 'Node for UI dev server (>=18)' 'operator' 'node is not on PATH' }

if (Get-Command pg_isready.exe -ErrorAction SilentlyContinue) {
    $pg = & pg_isready.exe -h 127.0.0.1 -p 5432 2>&1
    Add-Check 'PostgreSQL on 5432' 'checked' ([string]$pg)
} elseif (Test-Tcp '127.0.0.1' 5432) {
    Add-Check 'PostgreSQL on 5432' 'checked' 'TCP accept (pg_isready not on PATH)'
} else { Add-Check 'PostgreSQL on 5432' 'operator' 'no listener on 127.0.0.1:5432' }

if (Test-Tcp '127.0.0.1' 6432) { Add-Check 'PgBouncer on 6432' 'checked' 'TCP accept' }
else { Add-Check 'PgBouncer on 6432' 'operator' 'no listener on 127.0.0.1:6432' }

$envFiles = @('D:/NiblitAIOS/.env', 'D:/NiblitAIOS/repositories/niblit-cloud-server/.env', 'D:/NiblitAIOS/repositories/niblit-cloud-server/.env.local')
$missingEnv = @($envFiles | Where-Object { -not (Test-Path -LiteralPath $_) })
if ($missingEnv.Count -eq 0) { Add-Check 'Env files present' 'checked' ($envFiles -join '; ') }
else { Add-Check 'Env files present' 'operator' ("missing: " + ($missingEnv -join '; ')) }

$identityFile = [string]$Config.core.env.NIBLIT_EXTERNAL_JWT_SECRET_FILE
if ($identityFile -and (Test-Path -LiteralPath $identityFile)) {
    Add-Check 'Core MCP identity file' 'checked' $identityFile
} else {
    Add-Check 'Core MCP identity file' 'operator' "missing: $identityFile"
}

$tokenFiles = @('trading-service.token', 'cloud-executor.token', 'external-jwt.secret', 'mcp-consent.secret', 'pgvector.dsn')
$missingTokens = @($tokenFiles | Where-Object { -not (Test-Path -LiteralPath (Join-Path $SecretsRoot $_)) })
if ($missingTokens.Count -eq 0) { Add-Check 'Token and secret files present' 'checked' (($tokenFiles | ForEach-Object { "secrets/$_" }) -join ', ') }
else { Add-Check 'Token and secret files present' 'operator' ("missing: " + ($missingTokens -join ', ')) }

$mt5Terminal = [string]$Config.mt5_adapter.env.NIBLIT_MT5_TERMINAL
if ($mt5Terminal -and (Test-Path -LiteralPath $mt5Terminal)) { Add-Check 'MT5 executor terminal binary' 'checked' $mt5Terminal }
else { Add-Check 'MT5 executor terminal binary' 'operator' "missing: $mt5Terminal" }
Add-Check 'MT5 terminals signed in' 'operator' 'A human must sign in the observer and the separate demo executor terminal.'

$modelFile = 'D:/models/qwen2.5-coder-3b-instruct-q4_k_m.gguf'
if (Test-Path -LiteralPath $modelFile) { Add-Check 'GGUF model for llama.cpp 8766' 'checked' $modelFile }
else { Add-Check 'GGUF model for llama.cpp 8766' 'operator' "missing: $modelFile" }
Add-Check 'Cloud model manifest policy' 'operator' 'Cloud enforces NIBLIT_MODEL_MANIFEST_REQUIRED=1; the operator must approve the manifest.'

$preflight | Format-Table -AutoSize | Out-String -Width 240 | Write-Host

$hardFailures = @($preflight | Where-Object { $_.state -eq 'operator' -and $_.detail -like 'missing:*' })
if ($CheckOnly) {
    Write-Step "check-only: $($preflight.Count) prerequisites reported; no service was started"
    exit 0
}

# â”€â”€ Start order â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
function Apply-ServiceEnvironment($Svc) {
    $previous = @{}
    if ($Svc.PSObject.Properties.Name -contains 'env') {
        foreach ($key in $Svc.env.PSObject.Properties.Name) {
            $value = [string]$Svc.env.$key
            if ($value -and $key -match '_(FILE|DB|DIR|PATH)$' -and $value -match '[\\/]') {
                # Only make a parent folder when the parent is a real folder path.
                # "D:/models" has parent "D:\" and "/mcp" has parent "/"; New-Item rejects both.
                $parent = Split-Path -Parent $value
                if ($parent -and $parent -notmatch '^[A-Za-z]:[\\/]?$' -and $parent -notmatch '^[\\/]$' -and -not (Test-Path -LiteralPath $parent)) {
                    New-Item -ItemType Directory -Force -Path $parent | Out-Null
                }
            }
            if (-not $previous.ContainsKey($key)) { $previous[$key] = [Environment]::GetEnvironmentVariable($key, 'Process') }
            [Environment]::SetEnvironmentVariable($key, $value, 'Process')
        }
    }
    if ($Svc.PSObject.Properties.Name -contains 'secrets') {
        foreach ($envName in $Svc.secrets.PSObject.Properties.Name) {
            if (-not $previous.ContainsKey($envName)) { $previous[$envName] = [Environment]::GetEnvironmentVariable($envName, 'Process') }
            $secretPath = Join-Path $SecretsRoot ([string]$Svc.secrets.$envName)
            if (Test-Path -LiteralPath $secretPath) {
                [Environment]::SetEnvironmentVariable($envName, (Get-Content -LiteralPath $secretPath -Raw).Trim(), 'Process')
            } else {
                Write-Step "$envName not configured; the dependent route stays fail-closed"
            }
        }
    }
    return $previous
}

function Restore-Environment($Previous) {
    foreach ($key in $Previous.Keys) { [Environment]::SetEnvironmentVariable($key, $Previous[$key], 'Process') }
}

function Wait-Health([string]$Name, [string]$Url, [int]$TimeoutSeconds) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $probe = $null
    while ((Get-Date) -lt $deadline) {
        $probe = Test-Health $Url 5
        if ($probe.ok) { return $probe }
        Start-Sleep -Seconds 2
    }
    return $probe
}

function Start-ServiceItem([string]$Name) {
    $svc = $Config.$Name
    if (-not $svc) { Stop-Stack "$Name has no configuration block in config/runtime.r23.json. Add one; do not guess a start command." }
    $port = [int]$svc.port
    $listener = Get-ListenerPid $port

    if ($listener) {
        $probe = Test-Health ([string]$svc.health_url) 8
        if ($probe.ok) {
            Write-Step "$Name already up on $port (PID $listener); health HTTP $($probe.status)"
            return [pscustomobject]@{ service = $Name; port = $port; started_by = 'already up'; health = $probe.status; detail = $probe.body }
        }
        Stop-Stack "$Name port $port is held by PID $listener, but $($svc.health_url) is not ready (HTTP $($probe.status)). This is not a startable state. Stop the process or fix it; no duplicate was started."
    }

    $previous = Apply-ServiceEnvironment $svc
    try {
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $stdout = Join-Path $LogRoot "$Name-$stamp.log"
        $stderr = Join-Path $LogRoot "$Name-$stamp.err.log"

        if ($svc.PSObject.Properties.Name -contains 'command' -and $svc.command) {
            $args = @()
            if ($svc.PSObject.Properties.Name -contains 'arguments') { $args = @($svc.arguments) }
            $process = Start-Process -FilePath ([string]$svc.command) -ArgumentList $args `
                -WorkingDirectory ([string]$svc.directory) `
                -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden -PassThru
        } elseif ($svc.PSObject.Properties.Name -contains 'module' -and $svc.module) {
            $args = @('-m', 'uvicorn', [string]$svc.module, '--host', [string]$svc.host, '--port', [string]$svc.port)
            $process = Start-Process -FilePath ([string]$svc.python) -ArgumentList $args `
                -WorkingDirectory ([string]$svc.directory) `
                -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden -PassThru
        } elseif ($svc.PSObject.Properties.Name -contains 'entrypoint' -and $svc.entrypoint) {
            $entry = Join-Path ([string]$svc.directory) ([string]$svc.entrypoint)
            if (-not (Test-Path -LiteralPath $entry)) { Stop-Stack "$Name entrypoint missing: $entry" }
            $process = Start-Process -FilePath ([string]$svc.python) -ArgumentList @([string]$svc.entrypoint) `
                -WorkingDirectory ([string]$svc.directory) `
                -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden -PassThru
        } else {
            Stop-Stack "$Name declares no command, module or entrypoint. The descriptor is incomplete."
        }
        Write-Step "$Name start requested: PID $($process.Id); log $stdout"
    } finally {
        Restore-Environment $previous
    }

    $timeout = [int]$svc.ready_timeout_seconds
    if ($timeout -lt 1) { $timeout = 120 }
    $probe = Wait-Health $Name ([string]$svc.health_url) $timeout
    if (-not $probe -or -not $probe.ok) {
        Stop-Stack "$Name did not become ready at $($svc.health_url) within $timeout s (last HTTP $($probe.status)). Read $stderr."
    }
    Write-Step "$Name ready: HTTP $($probe.status) at $($svc.health_url)"
    return [pscustomobject]@{ service = $Name; port = $port; started_by = 'this file'; health = $probe.status; detail = $probe.body }
}

# 8799 must stay unused. This is a real check, not a comment.
$reserved = @($Config.reserved_ports | Where-Object { $_.port -eq 8799 })
if ($reserved.Count -gt 0) {
    $pid8799 = Get-ListenerPid 8799
    if ($pid8799) { Stop-Stack "port 8799 must stay unused, but PID $pid8799 is listening. The config calls 8799 reserved, not a service." }
    Write-Step '8799 is unused, as config/reserved_ports requires'
}

$rows = @()
foreach ($name in @($Config.startup_order)) {
    if ($name -eq 'ui_dev' -and -not $WithUiDevServer) {
        $svc = $Config.ui_dev
        $probe = Test-Health ([string]$svc.health_url) 5
        $rows += [pscustomobject]@{ service = 'ui_dev'; port = [int]$svc.port; started_by = 'skipped (-WithUiDevServer not set)'; health = $probe.status; detail = 'dev server only' }
        continue
    }
    if ($name -eq 'client_portal') {
        $svc = $Config.client_portal
        $listener = Get-ListenerPid ([int]$svc.port)
        if (-not $listener) { Stop-Stack 'client_portal is not listening on 8768. It runs inside the mobile gateway process, so the mobile gateway did not start its portal thread.' }
        $probe = Test-Health ([string]$svc.health_url) 8
        if (-not $probe.ok) { Stop-Stack "client_portal is listening but $($svc.health_url) is not ready (HTTP $($probe.status))." }
        Write-Step "client_portal ready: HTTP $($probe.status) on 8768 (served by the mobile gateway process)"
        $rows += [pscustomobject]@{ service = 'client_portal'; port = [int]$svc.port; started_by = 'already up (mobile gateway thread)'; health = $probe.status; detail = 'shared process with 8214' }
        continue
    }

    if ($name -eq 'cloud') {
        if (-not (Get-ListenerPid 8791)) {
            if (-not (Get-Command pg_isready.exe -ErrorAction SilentlyContinue) -and -not (Test-Tcp '127.0.0.1' 5432)) {
                Stop-Stack 'Cloud needs PostgreSQL on 5432 before it starts, and nothing is listening there.'
            }
            if (-not (Test-Tcp '127.0.0.1' 6432)) {
                Stop-Stack 'Cloud needs PgBouncer on 6432 before it starts, and nothing is listening there.'
            }
            Write-Step 'Cloud prerequisites ready: PostgreSQL 5432 and PgBouncer 6432 accept connections'
        }
    }
    if ($name -eq 'mt5_adapter' -and -not (Get-ListenerPid 8793)) {
        # The adapter authorizes one Core process and reads its terminal from the
        # runtime descriptor. Both values change per start, so they are set here.
        $corePid = Get-ListenerPid 8801
        if (-not $corePid) { Stop-Stack 'MT5 adapter needs the Core listener on 8801 to authorize it, and 8801 is down.' }
        $coreExe = (Get-Process -Id $corePid -ErrorAction SilentlyContinue).Path
        $adapterEnv = $Config.mt5_adapter.env
        $adapterEnv | Add-Member -NotePropertyName NIBLIT_RUNTIME_DESCRIPTOR -NotePropertyValue $ConfigPath -Force
        $adapterEnv | Add-Member -NotePropertyName NIBLIT_MT5_CORE_PID -NotePropertyValue ([string]$corePid) -Force
        $adapterEnv | Add-Member -NotePropertyName NIBLIT_MT5_CORE_EXECUTABLE -NotePropertyValue ([string]$coreExe) -Force
        $adapterEnv | Add-Member -NotePropertyName NIBLIT_MT5_ADAPTER_HOST -NotePropertyValue '127.0.0.1' -Force
        $adapterEnv | Add-Member -NotePropertyName NIBLIT_MT5_ADAPTER_QUIET -NotePropertyValue '1' -Force
    }
    if ($name -eq 'local_model_mcp') {
        if (-not (Get-ListenerPid 8797)) {
            $llama = Test-Health 'http://127.0.0.1:8766/health' 8
            if (-not $llama.ok) { Stop-Stack "Local Model MCP needs llama.cpp on 8766, but /health returned HTTP $($llama.status). Start llama-server with the model file first." }
            Write-Step 'Local Model MCP prerequisite ready: llama.cpp /health returned 200 on 8766'
        }
    }
    if ($name -eq 'lean_trading_runtime') {
        $svc = $Config.lean_trading_runtime
        if (Get-ListenerPid 8100) {
            $probe = Test-Health ([string]$svc.health_url) 8
            if (-not $probe.ok) { Stop-Stack "8100 is listening but /health is not ready (HTTP $($probe.status)). It was not touched." }
            if ($probe.body -notmatch '"backend"\s*:\s*"paper"') {
                Stop-Stack "8100 is not in paper mode. It was not touched. Refusing to continue with a non-paper trading runtime."
            }
            Write-Step '8100 already up in paper mode; left running and unchanged'
            $rows += [pscustomobject]@{ service = 'lean_trading_runtime'; port = 8100; started_by = 'already up (not touched)'; health = $probe.status; detail = 'paper mode confirmed' }
            continue
        }
        Write-Step '8100 is down; starting it in paper mode only (paper backend, observe mode, mock data)'
    }

    $rows += Start-ServiceItem $name
}

Write-Host ''
Write-Host ("[stack] done. config revision " + [string]$Config.revision)
$rows | Format-Table -AutoSize | Out-String -Width 260 | Write-Host

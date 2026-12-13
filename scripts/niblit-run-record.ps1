param(
    [ValidateSet('start', 'observe')]
    [string]$Action = 'observe',
    [string]$Note = ''
)
$ErrorActionPreference = 'Stop'

# Writes a run record for one start attempt or one observation.
# It starts or stops nothing itself. A 'start' run calls the one start path
# (scripts/Start-Niblit-Stack.ps1) and records what it said, then observes.

$repo = 'D:\NiblitAIOS\repositories\Niblit'
$descriptor = Join-Path $repo 'config\runtime.r23.json'
$cfg = Get-Content -LiteralPath $descriptor -Raw | ConvertFrom-Json

$stateRoot = Join-Path $cfg.state_directory 'runs'
$logRoot = Join-Path $cfg.state_directory 'run-logs'
if (-not (Test-Path $stateRoot)) { New-Item -ItemType Directory -Path $stateRoot -Force | Out-Null }
if (-not (Test-Path $logRoot)) { New-Item -ItemType Directory -Path $logRoot -Force | Out-Null }

$runId = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + $Action
$startedAt = Get-Date
$descriptorHash = (Get-FileHash -LiteralPath $descriptor -Algorithm SHA256).Hash

$startExit = $null
$stopReason = $null
$startLog = $null
$startLines = @()

if ($Action -eq 'start') {
    $startLog = Join-Path $logRoot ($runId + '-start.log')
    Push-Location $repo
    try {
        $startLines = @(& powershell -NoProfile -ExecutionPolicy Bypass -File 'scripts\Start-Niblit-Stack.ps1' 2>&1 |
            ForEach-Object {
                $line = [string]$_
                Write-Output $line
                Add-Content -LiteralPath $startLog -Value $line
                $line
            })
        $startExit = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    $stopLine = $startLines | Where-Object { $_ -match '\[stack\]\[STOP\]' } | Select-Object -Last 1
    if ($stopLine) { $stopReason = ($stopLine -replace '.*\[STOP\]\s*', '').Trim() }
}

# Observe, whatever the start did.
$reconcileRaw = @(& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repo 'scripts\niblit-reconcile.ps1') -Json 2>$null)
$reconcileExit = $LASTEXITCODE
$observed = $null
if ($reconcileRaw.Count -gt 0) {
    try { $observed = ($reconcileRaw -join "`n") | ConvertFrom-Json } catch { $observed = $null }
}

$finishedAt = Get-Date
$record = [pscustomobject]@{
    run_id          = $runId
    action          = $Action
    note            = $Note
    started_at      = $startedAt.ToString('o')
    finished_at     = $finishedAt.ToString('o')
    duration_s      = [math]::Round(($finishedAt - $startedAt).TotalSeconds, 1)
    descriptor      = [pscustomobject]@{
        path     = $descriptor
        revision = $cfg.revision
        sha256   = $descriptorHash
    }
    start           = [pscustomobject]@{
        exit_code   = $startExit
        stop_reason = $stopReason
        log         = $startLog
        lines       = @($startLines | Where-Object { $_ -match '\[stack\]' })
    }
    observed        = $observed
    reconcile_exit  = $reconcileExit
}

$recordPath = Join-Path $stateRoot ($runId + '.json')
$record | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $recordPath -Encoding UTF8

# Keep one pointer to the newest record, written by replace so a reader never
# sees half a file.
$latestPath = Join-Path $cfg.state_directory 'latest-run.json'
$tempPath = $latestPath + '.tmp'
$record | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $tempPath -Encoding UTF8
Move-Item -LiteralPath $tempPath -Destination $latestPath -Force

Write-Output ''
Write-Output ('run: ' + $runId)
Write-Output ('record: ' + $recordPath)
if ($stopReason) { Write-Output ('stopped: ' + $stopReason) }
Write-Output ('observed services: ' + @($observed.services).Count + '; findings: ' + @($observed.findings).Count)

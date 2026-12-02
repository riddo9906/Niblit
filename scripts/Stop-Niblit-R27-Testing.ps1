[CmdletBinding()]
param([switch]$Force)

$ErrorActionPreference = 'Stop'
$bundleRoot = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\') + '\'
$buildId = 'r27-mcp-20261129-02'
$testData = Join-Path $env:LOCALAPPDATA "Niblit\testing-$buildId"
$manifestPath = Join-Path $testData 'processes.json'

if (-not (Test-Path $manifestPath -PathType Leaf)) {
    throw "No process manifest found for this candidate: $manifestPath"
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json

function Get-CandidateProcess([object]$ProcessId) {
    if (-not $ProcessId) { return $null }
    $wmi = Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$ProcessId)" -ErrorAction SilentlyContinue
    if (-not $wmi -or -not $wmi.ExecutablePath) { return $null }
    if (-not $wmi.ExecutablePath.StartsWith($bundleRoot, [StringComparison]::OrdinalIgnoreCase)) {
        Write-Warning "Refusing to target PID $ProcessId outside this candidate bundle: $($wmi.ExecutablePath)"
        return $null
    }
    return $wmi
}

function Get-CandidateProcessesByName([string[]]$Names) {
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -in $Names -and $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($bundleRoot, [StringComparison]::OrdinalIgnoreCase)
    })
}

function Invoke-ServiceShutdown([string]$Url, [string]$KeyPath) {
    try {
        if (-not (Test-Path $KeyPath -PathType Leaf)) { return }
        $key = (Get-Content -LiteralPath $KeyPath -Raw).Trim()
        if (-not $key) { return }
        Invoke-RestMethod -Uri "$Url/internal/desktop/shutdown" -Method Post -Headers @{ 'X-Niblit-Service-Key' = $key } -TimeoutSec 5 | Out-Null
        Write-Host "Graceful shutdown requested: $Url"
        $key = $null
    } catch {
        Write-Warning "Graceful shutdown endpoint unavailable at $Url : $($_.Exception.Message)"
    }
}

function Wait-Exit([int]$ProcessId, [int]$Seconds = 20) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        if (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) { return $true }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    return -not [bool](Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)
}

$processes = $manifest.processes
$urls = $manifest.urls
$keys = $manifest.service_key_files

# Closing the Tauri window releases main.py's UI wait; Core then performs its
# own orderly shutdown of its owned Cloud, Lean trading and Freqtrade children.
$uiInfo = Get-CandidateProcess $processes.ui
if (-not $uiInfo) {
    $uiInfo = Get-CandidateProcessesByName @('niblit-ui.exe') | Select-Object -First 1
}
if ($uiInfo) {
    try {
        $uiProcess = Get-Process -Id $uiInfo.ProcessId -ErrorAction Stop
        if ($uiProcess.MainWindowHandle -ne 0) {
            [void]$uiProcess.CloseMainWindow()
            Write-Host "Closed candidate UI window (PID $($uiInfo.ProcessId))."
        }
    } catch {
        Write-Warning "Could not close candidate UI window: $($_.Exception.Message)"
    }
}

$coreInfo = Get-CandidateProcess $processes.core
if ($coreInfo) {
    if (Wait-Exit -ProcessId ([int]$coreInfo.ProcessId) -Seconds 30) {
        Write-Host "Core exited cleanly (PID $($coreInfo.ProcessId))."
    } else {
        Write-Warning "Core PID $($coreInfo.ProcessId) is still running after the UI close request."
    }
}

# Core normally owns Cloud shutdown. This authenticated local request is a
# fallback for the case where Core was interrupted before its cleanup ran.
Invoke-ServiceShutdown $urls.cloud $keys.core_cloud
Invoke-ServiceShutdown $urls.lean_analysis $keys.lean_analysis
Invoke-ServiceShutdown ($urls.mcp -replace '/mcp$', '') $keys.mcp_gateway

$tracked = @(
    $processes.core, $processes.ui, $processes.cloud,
    $processes.lean_analysis, $processes.lean_algos,
    $processes.freqtrade, $processes.mcp_gateway
) | Where-Object { $_ } | ForEach-Object { [int]$_ }

# Recover PIDs if startup failed before the final manifest update. The exact
# executable-path prefix is still required, so dev/other-release processes stay safe.
$fallbackNames = @(
    'niblit.exe', 'niblit-ui.exe', 'niblit-cloud.exe',
    'niblit-lean-analysis.exe', 'niblit-lean-algos.exe',
    'niblit-freqtrade-worker.exe', 'niblit-mcp-gateway.exe'
)
$tracked += (Get-CandidateProcessesByName $fallbackNames | ForEach-Object { [int]$_.ProcessId })
$tracked = $tracked | Select-Object -Unique

Start-Sleep -Seconds 3
$remaining = @()
foreach ($pidValue in $tracked) {
    $candidate = Get-CandidateProcess $pidValue
    if ($candidate) { $remaining += $candidate }
}

if ($remaining.Count -gt 0 -and $Force) {
    foreach ($candidate in $remaining) {
        Write-Warning "Force-stopping only candidate-owned $($candidate.Name) PID $($candidate.ProcessId)"
        Stop-Process -Id $candidate.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 2
    $remaining = @()
    foreach ($pidValue in $tracked) {
        $candidate = Get-CandidateProcess $pidValue
        if ($candidate) { $remaining += $candidate }
    }
}

if ($remaining.Count -gt 0) {
    Write-Warning 'Candidate processes remain:'
    $remaining | Select-Object ProcessId,Name,ExecutablePath | Format-Table -AutoSize
    Write-Warning 'Run this script again with -Force only if graceful shutdown cannot complete.'
} else {
    Write-Host "R27 candidate processes have stopped. Logs and isolated state were preserved at $testData"
}

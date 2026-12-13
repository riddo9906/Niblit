param(
    [string]$Descriptor = '',
    [switch]$Json
)
$ErrorActionPreference = 'Stop'

# Read-only. Reads the descriptor and reports what is actually listening.
# It never starts, stops or restarts anything.

$repo = 'D:\NiblitAIOS\repositories\Niblit'
if (-not $Descriptor) { $Descriptor = Join-Path $repo 'config\runtime.r23.json' }
if (-not (Test-Path -LiteralPath $Descriptor)) { throw ('descriptor not found: ' + $Descriptor) }
$cfg = Get-Content -LiteralPath $Descriptor -Raw | ConvertFrom-Json

function Get-PortFromUrl([string]$url) {
    if (-not $url) { return $null }
    try {
        $u = [uri]$url
        if ($u.Port -gt 0) { return $u.Port }
        if ($u.Scheme -eq 'https') { return 443 }
        return 80
    } catch { return $null }
}

$rows = @()
$findings = @()

foreach ($dep in @($cfg.dependencies)) {
    $port = Get-PortFromUrl $dep.url
    $expected = 1
    if ($dep.PSObject.Properties.Name -contains 'expected_instances') { $expected = [int]$dep.expected_instances }

    $pids = @()
    if ($port) {
        $pids = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty OwningProcess -Unique)
    }

    $procs = @()
    foreach ($procId in $pids) {
        $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $procId) -ErrorAction SilentlyContinue
        if (-not $p) { continue }
        $started = ''
        try { $started = (Get-Process -Id $procId -ErrorAction Stop).StartTime.ToString('yyyy-MM-dd HH:mm:ss') } catch { $started = 'unknown' }
        $procs += [pscustomobject]@{
            pid     = $procId
            name    = $p.Name
            started = $started
            exe     = $p.ExecutablePath
            cmd     = $p.CommandLine
        }
    }

    $health = 'not-listening'
    if ($dep.url -and $procs.Count -gt 0) {
        try {
            $r = Invoke-WebRequest -Uri $dep.url -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
            $health = [string]$r.StatusCode
        } catch {
            $code = $null
            if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
            if ($code) { $health = [string]$code } else { $health = 'no-response' }
        }
    }

    $state = 'down'
    if ($procs.Count -eq 1) { $state = 'up' }
    elseif ($procs.Count -gt 1) { $state = 'duplicate' }

    $rows += [pscustomobject]@{
        service   = $dep.name
        kind      = $dep.kind
        port      = $port
        expected  = $expected
        listeners = $procs.Count
        state     = $state
        health    = $health
        pids      = (@($procs | ForEach-Object { $_.pid }) -join ',')
        started   = (@($procs | ForEach-Object { $_.started }) -join ',')
        exe       = (@($procs | ForEach-Object { $_.exe }) -join ';')
        cmd       = (@($procs | ForEach-Object { $_.cmd }) -join ';')
    }

    if ($state -eq 'duplicate') {
        $findings += ('duplicate listener: {0} on {1} has {2} listeners (declared {3})' -f $dep.name, $port, $procs.Count, $expected)
    }
    if ($state -eq 'up' -and ($health -eq 'no-response' -or $health -eq '5xx')) {
        $findings += ('listening but not answering: {0} on {1}, health {2}' -f $dep.name, $port, $health)
    }
    if ($state -eq 'down' -and $dep.required) {
        $findings += ('required but down: {0} on {1}' -f $dep.name, $port)
    }
}

$result = [pscustomobject]@{
    descriptor_revision = $cfg.revision
    descriptor          = $Descriptor
    observed_at         = (Get-Date).ToString('o')
    services            = $rows
    findings            = $findings
}

if ($Json) {
    $result | ConvertTo-Json -Depth 6
} else {
    $rows | Select-Object service, kind, port, expected, listeners, state, health, pids, started |
        Format-Table -AutoSize | Out-String -Width 200 | Write-Output
    if ($findings.Count -eq 0) {
        Write-Output 'findings: none'
    } else {
        Write-Output 'findings:'
        foreach ($f in $findings) { Write-Output (' - ' + $f) }
    }
}

if ($findings.Count -gt 0) { exit 2 } else { exit 0 }

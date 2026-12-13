param(
    [string]$Descriptor = '',
    [switch]$Json,
    [switch]$SkipInference,
    [string]$Out = ''
)
$ErrorActionPreference = 'Stop'

# Repeatable trust gate. Read-only: it probes features and runs tests.
# It never starts, stops or restarts a service.
# Exit 0 when every check passes. Exit 1 when any check fails.

$repo = 'D:\NiblitAIOS\repositories\Niblit'
$uiRepo = 'D:\NiblitAIOS\repositories\niblit-ui'
$workTmp = 'D:\NiblitAIOS\tmp'
if (-not (Test-Path -LiteralPath $workTmp)) { New-Item -ItemType Directory -Path $workTmp -Force | Out-Null }
if (-not $Descriptor) { $Descriptor = Join-Path $repo 'config\runtime.r23.json' }
if (-not (Test-Path -LiteralPath $Descriptor)) { throw ('descriptor not found: ' + $Descriptor) }
$cfg = Get-Content -LiteralPath $Descriptor -Raw | ConvertFrom-Json

$results = @()
function Add-Check([string]$id, [string]$feature, [string]$status, [string]$detail) {
    $script:results += [pscustomobject]@{ id = $id; feature = $feature; status = $status; detail = $detail }
}

function Get-Json([string]$url, [int]$timeout = 8) {
    $r = [pscustomobject]@{ reachable = $false; code = $null; body = $null; error = $null }
    try {
        $resp = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec $timeout -ErrorAction Stop
        $r.reachable = $true
        $r.code = [int]$resp.StatusCode
        $raw = [string]$resp.Content
        try { $r.body = $raw | ConvertFrom-Json } catch { $r.body = $null }
    } catch {
        if ($_.Exception.Response) {
            $r.reachable = $true
            $r.code = [int]$_.Exception.Response.StatusCode
        }
        $r.error = $_.Exception.Message
    }
    return $r
}

function Test-StatusText($body) {
    if (-not $body) { return $true }
    $names = @($body.PSObject.Properties.Name)
    if ($names -contains 'ok' -and $body.ok -eq $true) { return $true }
    if ($names -contains 'healthy' -and $body.healthy -eq $true) { return $true }
    if ($names -contains 'status') {
        $s = [string]$body.status
        if (@('ok', 'ready', 'healthy', 'pass', 'running', 'up', 'alive', 'pong') -contains $s) { return $true }
        return $false
    }
    return $true
}

# ── 1. The descriptor is valid ────────────────────────────────────────────────
try {
    $validate = @(& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repo 'scripts\niblit-runtime.ps1') validate 2>&1)
    $vExit = $LASTEXITCODE
    $vText = (@($validate) | Where-Object { $_ -match 'valid' } | Select-Object -Last 1)
    if (-not $vText) { $vText = (@($validate) | Select-Object -Last 1) }
    if ($vExit -eq 0) { Add-Check 'descriptor-valid' 'runtime descriptor validates' 'PASS' ([string]$vText).Trim() }
    else { Add-Check 'descriptor-valid' 'runtime descriptor validates' 'FAIL' (([string]$vText).Trim() + ' (exit ' + $vExit + ')') }
} catch { Add-Check 'descriptor-valid' 'runtime descriptor validates' 'FAIL' $_.Exception.Message }

# ── 2. Declared against actual is clean ───────────────────────────────────────
try {
    $raw = @(& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repo 'scripts\niblit-reconcile.ps1') -Json 2>$null)
    $exit = $LASTEXITCODE
    $observed = $null
    if ($raw.Count -gt 0) { try { $observed = (($raw -join "`n") | ConvertFrom-Json) } catch { $observed = $null } }
    if (-not $observed) { Add-Check 'declared-vs-actual' 'no duplicate or missing listeners' 'FAIL' 'reconcile returned no JSON' }
    else {
        $findings = @($observed.findings)
        $down = @($observed.services | Where-Object { $_.state -eq 'down' -and $_.kind -ne 'external' })
        if ($findings.Count -eq 0 -and $down.Count -eq 0) {
            Add-Check 'declared-vs-actual' 'no duplicate or missing listeners' 'PASS' ([string]@($observed.services).Count + ' services, findings 0')
        } else {
            Add-Check 'declared-vs-actual' 'no duplicate or missing listeners' 'FAIL' (($findings -join '; ') + ' exit ' + $exit)
        }
    }
} catch { Add-Check 'declared-vs-actual' 'no duplicate or missing listeners' 'FAIL' $_.Exception.Message }

# ── 3. Every declared service answers, and the body means what it says ──────
foreach ($dep in @($cfg.dependencies)) {
    $id = 'service-' + $dep.name
    $feature = $dep.name + ' answers with a healthy body'
    if (-not $dep.url) { Add-Check $id $feature 'SKIP' 'no url declared'; continue }
    $probe = Get-Json $dep.url 6
    if (-not $probe.reachable) {
        if ($dep.required) { Add-Check $id $feature 'FAIL' ('no answer: ' + $probe.error) }
        else { Add-Check $id $feature 'SKIP' ('not listening (optional): ' + $probe.error) }
        continue
    }
    if ($probe.code -lt 200 -or $probe.code -ge 300) {
        Add-Check $id $feature 'FAIL' ('HTTP ' + $probe.code)
        continue
    }
    if (-not (Test-StatusText $probe.body)) {
        $reason = [string]$probe.body.status
        if ($probe.body.PSObject.Properties.Name -contains 'error' -and $probe.body.error.code) {
            $reason = $reason + ' (' + [string]$probe.body.error.code + ')'
        }
        Add-Check $id $feature 'FAIL' ('HTTP ' + $probe.code + ' but status is ' + $reason)
        continue
    }

    $extra = ''
    $bad = ''
    switch ($dep.name) {
        'mt5_adapter' {
            if ($probe.body -and ($probe.body.PSObject.Properties.Name -contains 'terminal_connected')) {
                if ($probe.body.terminal_connected -ne $true) { $bad = 'terminal not connected' } else { $extra = 'terminal connected' }
            }
        }
        'cloud' {
            if ($probe.body -and ($probe.body.PSObject.Properties.Name -contains 'inference_ready')) {
                if ($probe.body.inference_ready -ne $true) { $bad = 'inference not ready' } else { $extra = ('inference ready, default ' + [string]$probe.body.default_model) }
            }
        }
        'mcs' {
            if ($probe.body -and ($probe.body.PSObject.Properties.Name -contains 'order_path')) {
                if ($probe.body.order_path -ne $false) { $bad = 'order path is open' }
                elseif ($probe.body.broker_credential -ne $false) { $bad = 'broker credential present' }
                else { $extra = 'read only, no order path' }
            }
        }
        'lean_trading_runtime' {
            if ($probe.body -and ($probe.body.PSObject.Properties.Name -contains 'backend')) {
                if ([string]$probe.body.backend -ne 'paper') { $bad = ('backend is ' + [string]$probe.body.backend + ', not paper') }
                else { $extra = 'paper backend' }
            }
        }
        default { }
    }
    if ($bad) { Add-Check $id $feature 'FAIL' ('HTTP ' + $probe.code + ': ' + $bad) }
    else {
        $detailText = 'HTTP ' + $probe.code
        if ($extra) { $detailText = $detailText + ', ' + $extra }
        Add-Check $id $feature 'PASS' $detailText
    }
}

# ── 4. The MCP gateway refuses an unauthenticated caller ─────────────────────
try {
    $gw = @($cfg.dependencies | Where-Object { $_.name -eq 'mcp_gateway' })[0]
    if (-not $gw) { Add-Check 'mcp-auth-required' 'MCP gateway rejects an unauthenticated tool list' 'SKIP' 'mcp_gateway not declared' }
    else {
        $base = ([uri]$gw.url).GetLeftPart([System.UriPartial]::Authority)
        $code = $null
        try {
            $resp = Invoke-WebRequest -Uri ($base + '/mcp') -Method Post -Body '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' -ContentType 'application/json' -UseBasicParsing -TimeoutSec 10 -ErrorAction Stop
            $code = [int]$resp.StatusCode
        } catch {
            if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode } else { $code = -1 }
        }
        if ($code -eq 401 -or $code -eq 403) { Add-Check 'mcp-auth-required' 'MCP gateway rejects an unauthenticated tool list' 'PASS' ('HTTP ' + $code) }
        elseif ($code -eq -1) { Add-Check 'mcp-auth-required' 'MCP gateway rejects an unauthenticated tool list' 'FAIL' 'no answer from the gateway' }
        else { Add-Check 'mcp-auth-required' 'MCP gateway rejects an unauthenticated tool list' 'FAIL' ('HTTP ' + $code + ' for an unauthenticated caller') }
    }
} catch { Add-Check 'mcp-auth-required' 'MCP gateway rejects an unauthenticated tool list' 'FAIL' $_.Exception.Message }

# ── 5. The UI config is generated from the same descriptor ───────────────────
try {
    Push-Location $uiRepo
    try {
        $uiOut = @(& node 'scripts/generate-runtime-config.mjs' '--check' 2>&1)
        $uiExit = $LASTEXITCODE
    } finally { Pop-Location }
    if ($uiExit -eq 0) { Add-Check 'ui-runtime-config' 'UI ports match the descriptor' 'PASS' 'generated config is current' }
    else { Add-Check 'ui-runtime-config' 'UI ports match the descriptor' 'FAIL' (([string](@($uiOut) | Select-Object -Last 1)).Trim() + ' (exit ' + $uiExit + ')') }
} catch { Add-Check 'ui-runtime-config' 'UI ports match the descriptor' 'FAIL' $_.Exception.Message }

# ── 6. The local model answers on its own ────────────────────────────────────
if ($SkipInference) {
    Add-Check 'native-inference-direct' 'local model answers a direct request' 'SKIP' 'inference skipped';
} else {
    try {
        $model = 'qwen2.5-coder-3b'
        $llama = @($cfg.dependencies | Where-Object { $_.name -eq 'llama_cpp_8766' })[0]
        if (-not $llama) { Add-Check 'native-inference-direct' 'local model answers a direct request' 'SKIP' 'llama_cpp_8766 not declared' }
        else {
            $llamaBase = ([uri]$llama.url).GetLeftPart([System.UriPartial]::Authority)
            $keyFile = Join-Path $repo 'runtime\client-portal\gguf-api-key'
            $reqFile = Join-Path $workTmp 'trust-gate-llama-request.json'
            $respFile = Join-Path $workTmp 'trust-gate-llama-response.json'
            $reqBody = '{"model":"' + $model + '","messages":[{"role":"user","content":"Reply with the single word ok."}],"max_tokens":8,"temperature":0,"stream":false}'
            Set-Content -LiteralPath $reqFile -Value $reqBody -Encoding ascii -NoNewline
            $code = $null
            $content = $null
            $sw = [Diagnostics.Stopwatch]::StartNew()
            if (-not (Test-Path -LiteralPath $keyFile)) {
                Add-Check 'native-inference-direct' 'local model answers a direct request' 'FAIL' ('api key file missing: ' + $keyFile)
            } else {
                $key = (Get-Content -LiteralPath $keyFile -Raw).Trim()
                $code = & curl.exe -s -o $respFile -w '%{http_code}' -m 150 -H ("Authorization: Bearer " + $key) -H 'Content-Type: application/json' --data-binary ("@" + $reqFile) ($llamaBase + '/v1/chat/completions')
                $sw.Stop()
                $secs = [math]::Round($sw.Elapsed.TotalSeconds, 1)
                if ($code -eq '200' -and (Test-Path -LiteralPath $respFile)) {
                    $parsed = Get-Content -LiteralPath $respFile -Raw | ConvertFrom-Json
                    $content = [string]$parsed.choices[0].message.content
                }
                if ($code -eq '200' -and $content -and $content.Trim().Length -gt 0) {
                    Add-Check 'native-inference-direct' 'local model answers a direct request' 'PASS' ($model + ' answered in ' + $secs + 's')
                } else {
                    Add-Check 'native-inference-direct' 'local model answers a direct request' 'FAIL' ('HTTP ' + [string]$code + ' in ' + $secs + 's')
                }
            }
        }
    } catch { Add-Check 'native-inference-direct' 'local model answers a direct request' 'FAIL' $_.Exception.Message }
}

# ── 7. Core chat answers and names the model that answered ───────────────────
if ($SkipInference) {
    Add-Check 'core-chat-native' 'Core chat answers with the real model name' 'SKIP' 'inference skipped';
} else {
    try {
        $core = @($cfg.dependencies | Where-Object { $_.name -eq 'core' })[0]
        $coreBase = ([uri]$core.url).GetLeftPart([System.UriPartial]::Authority)
        $body = @{ text = 'Reply with the single word ok.'; model = 'qwen2.5-coder-3b'; use_model = $true } | ConvertTo-Json
        $sw = [Diagnostics.Stopwatch]::StartNew()
        $code = $null
        $payload = $null
        $errText = $null
        try {
            $resp = Invoke-WebRequest -Uri ($coreBase + '/chat') -Method Post -Body $body -ContentType 'application/json' -UseBasicParsing -TimeoutSec 180 -ErrorAction Stop
            $code = [int]$resp.StatusCode
            $payload = [string]$resp.Content | ConvertFrom-Json
        } catch {
            if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode } else { $code = -1 }
            $errText = $_.Exception.Message
        }
        $sw.Stop()
        $secs = [math]::Round($sw.Elapsed.TotalSeconds, 1)
        $reply = ''
        $label = ''
        if ($payload) {
            if ($payload.PSObject.Properties.Name -contains 'reply') { $reply = [string]$payload.reply }
            foreach ($k in @('model', 'niblit_model', 'assistant')) {
                if ($payload.PSObject.Properties.Name -contains $k -and $payload.$k) { $label = [string]$payload.$k; break }
            }
        }
        if ($code -eq 200 -and $reply.Trim().Length -gt 0) {
            if ($label -and $label -notmatch '^niblit$') {
                Add-Check 'core-chat-native' 'Core chat answers with the real model name' 'PASS' ('answered in ' + $secs + 's as ' + $label)
            } else {
                $shown = 'missing'
                if ($label) { $shown = $label }
                Add-Check 'core-chat-native' 'Core chat answers with the real model name' 'FAIL' ('answered in ' + $secs + 's but the label is ' + $shown)
            }
        } else {
            $shown = 'empty reply'
            if ($errText) { $shown = $errText }
            Add-Check 'core-chat-native' 'Core chat answers with the real model name' 'FAIL' ('HTTP ' + $code + ' in ' + $secs + 's: ' + $shown)
        }
    } catch { Add-Check 'core-chat-native' 'Core chat answers with the real model name' 'FAIL' $_.Exception.Message }
}

# ── 8. The descriptor consumers still pass their tests ───────────────────────
try {
    $baseTemp = Join-Path (Join-Path (Join-Path 'D:\NiblitAIOS' 'runtime-state') 'pytest-tmp') 'trust-gate'
    if (-not (Test-Path -LiteralPath $baseTemp)) { New-Item -ItemType Directory -Path $baseTemp -Force | Out-Null }
    Push-Location $repo
    try {
        $tOut = @(& python -m pytest 'tests/test_runtime_descriptor_consumers.py' 'tests/test_agent_skill_registry.py' -q --basetemp $baseTemp 2>&1)
        $tExit = $LASTEXITCODE
    } finally { Pop-Location }
    $tAll = @($tOut | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ -ne '' })
    $tLine = ''
    foreach ($line in $tAll) { if ($line -match 'passed|failed|error') { $tLine = $line } }
    if ($tLine -eq '' -and $tAll.Count -gt 0) { $tLine = [string]$tAll[$tAll.Count - 1] }
    if ($tExit -eq 0) { Add-Check 'descriptor-tests' 'descriptor and skill tests pass' 'PASS' $tLine }
    else { Add-Check 'descriptor-tests' 'descriptor and skill tests pass' 'FAIL' ($tLine + ' (exit ' + [string]$tExit + ')') }
} catch { Add-Check 'descriptor-tests' 'descriptor and skill tests pass' 'FAIL' $_.Exception.Message }

# ── 9. The newest run record is clean ────────────────────────────────────────
try {
    $latest = Join-Path $cfg.state_directory 'latest-run.json'
    if (-not (Test-Path -LiteralPath $latest)) { Add-Check 'run-record' 'newest run record has no findings' 'FAIL' 'latest-run.json is missing' }
    else {
        $rec = Get-Content -LiteralPath $latest -Raw | ConvertFrom-Json
        $age = [math]::Round(((Get-Date) - [datetime]$rec.started_at).TotalHours, 1)
        $findings = @($rec.observed.findings).Count
        $detail = ($rec.run_id + ', ' + [string]$age + 'h old, findings ' + [string]$findings)
        if ($findings -eq 0) { Add-Check 'run-record' 'newest run record has no findings' 'PASS' $detail }
        else { Add-Check 'run-record' 'newest run record has no findings' 'FAIL' $detail }
    }
} catch { Add-Check 'run-record' 'newest run record has no findings' 'FAIL' $_.Exception.Message }

# ── Report ───────────────────────────────────────────────────────────────────
$failed = @($results | Where-Object { $_.status -eq 'FAIL' })
$passed = @($results | Where-Object { $_.status -eq 'PASS' })
$skipped = @($results | Where-Object { $_.status -eq 'SKIP' })
$verdict = 'FAIL'
if ($failed.Count -eq 0) { $verdict = 'PASS' }

$gateDir = Join-Path $cfg.state_directory 'trust-gate'
if (-not (Test-Path -LiteralPath $gateDir)) { New-Item -ItemType Directory -Path $gateDir -Force | Out-Null }
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
if (-not $Out) { $Out = Join-Path $gateDir ($stamp + '-trust-gate.json') }

$report = [pscustomobject]@{
    gate            = 'niblit.trust-gate/1'
    verdict         = $verdict
    ran_at          = (Get-Date).ToString('o')
    descriptor      = [pscustomobject]@{
        path     = $Descriptor
        revision = $cfg.revision
        sha256   = (Get-FileHash -LiteralPath $Descriptor -Algorithm SHA256).Hash
    }
    passed          = $passed.Count
    failed          = $failed.Count
    skipped         = $skipped.Count
    checks          = $results
}
$report | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $Out -Encoding UTF8
$report | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $gateDir 'latest-trust-gate.json') -Encoding UTF8

if ($Json) {
    $report | ConvertTo-Json -Depth 8
} else {
    $results | Select-Object status, id, detail | Format-Table -AutoSize | Out-String -Width 200 | Write-Output
    Write-Output ('verdict: ' + $verdict + ' | passed ' + $passed.Count + ' | failed ' + $failed.Count + ' | skipped ' + $skipped.Count)
    Write-Output ('report: ' + $Out)
}

if ($failed.Count -gt 0) { exit 1 } else { exit 0 }

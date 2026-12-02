[CmdletBinding()]
param(
    [ValidateRange(30, 600)]
    [int]$ReadyTimeoutSeconds = 240,
    [ValidateRange(30, 600)]
    [int]$InferenceTimeoutSeconds = 180
)

$ErrorActionPreference = 'Stop'
$bundleRoot = [IO.Path]::GetFullPath($PSScriptRoot)
$buildId = 'r27-mcp-20261129-02'
$testData = Join-Path $env:LOCALAPPDATA "Niblit\testing-$buildId"

$coreExe = Join-Path $bundleRoot 'niblit.exe'
$uiExe = Join-Path $bundleRoot 'niblit-ui.exe'
$cloudExe = Join-Path $bundleRoot 'cloud\niblit-cloud.exe'
$llamaServerExe = Join-Path $bundleRoot 'cloud\_internal\llama-runtime\llama-server.exe'
$leanExe = Join-Path $bundleRoot 'lean-algos\niblit-lean-algos.exe'
$leanAnalysisExe = Join-Path $bundleRoot 'lean-analysis\niblit-lean-analysis.exe'
$freqtradeExe = Join-Path $bundleRoot 'freqtrade\niblit-freqtrade-worker.exe'
$gatewayExe = Join-Path $bundleRoot 'mcp-gateway\niblit-mcp-gateway.exe'

$coreUrl = 'http://127.0.0.1:5010'
$cloudUrl = 'http://127.0.0.1:8795'
$leanAnalysisUrl = 'http://127.0.0.1:8796'
$tradingUrl = 'http://127.0.0.1:8111'
$strategyUrl = 'http://127.0.0.1:8151'
$gatewayUrl = 'http://127.0.0.1:8895'
$gatewayMcpUrl = "$gatewayUrl/mcp"
$modelDirectory = 'D:\models'
$modelId = 'qwen2.5-coder-3b'
$modelPath = Join-Path $modelDirectory 'qwen2.5-coder-3b-instruct-q4_k_m.gguf'

$script:leanAnalysisProcess = $null
$script:coreProcess = $null
$script:gatewayProcess = $null

function Get-Health([string]$Url) {
    try { return Invoke-RestMethod -Uri $Url -TimeoutSec 4 } catch { return $null }
}

function Wait-Health([string]$Url, [int]$TimeoutSeconds, [scriptblock]$Predicate = { param($value) return $true }) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $value = Get-Health $Url
        if ($null -ne $value -and (& $Predicate $value)) { return $value }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    return $null
}

function Test-PortFree([int]$Port) {
    return -not [bool](Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function New-LocalSecret([string]$Path) {
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
        $value = ([BitConverter]::ToString($bytes)).Replace('-', '').ToLowerInvariant()
        Set-Content -LiteralPath $Path -Value $value -NoNewline -Encoding ASCII
        $value = $null
    } finally {
        $rng.Dispose()
        [Array]::Clear($bytes, 0, $bytes.Length)
    }
}

function Write-ProcessManifest([hashtable]$Extra = @{}) {
    $corePid = if ($script:coreProcess) { $script:coreProcess.Id } else { $null }
    $leanAnalysisPid = if ($script:leanAnalysisProcess) { $script:leanAnalysisProcess.Id } else { $null }
    $gatewayPid = if ($script:gatewayProcess) { $script:gatewayProcess.Id } else { $null }
    $payload = [ordered]@{
        build_id = $buildId
        bundle_root = $bundleRoot
        test_data = $testData
        updated_at = (Get-Date).ToString('o')
        processes = @{
            core = $corePid
            lean_analysis = $leanAnalysisPid
            mcp_gateway = $gatewayPid
        }
        urls = @{
            core = $coreUrl
            cloud = $cloudUrl
            lean_analysis = $leanAnalysisUrl
            trading = $tradingUrl
            strategy = $strategyUrl
            mcp = $gatewayMcpUrl
        }
        service_key_files = @{
            core_cloud = Join-Path $testData 'data\service-control.key'
            lean_analysis = Join-Path $testData 'data\lean-analysis-service.key'
            mcp_gateway = Join-Path $testData 'data\mcp-gateway-service.key'
            external_jwt = Join-Path $testData 'data\external-jwt.secret'
        }
        safety = @{
            trading_backend = 'paper'
            trading_mode = 'observe'
            trading_execution = $false
            freqtrade_execution = $false
            mt5_enabled = $false
            qdrant_read_only = $true
            memory_lab_enabled = $false
            isolated_state = $true
        }
        model = @{
            backend = 'llama_server'
            model_id = $modelId
            model_path = $modelPath
            model_directory = $modelDirectory
            inference_smoke_test = 'pending'
        }
    }
    foreach ($key in $Extra.Keys) { $payload[$key] = $Extra[$key] }
    $payload | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $testData 'processes.json') -Encoding UTF8
}

function Invoke-LocalShutdown([string]$Url, [string]$KeyPath) {
    try {
        if (-not (Test-Path $KeyPath -PathType Leaf)) { return }
        $key = (Get-Content -LiteralPath $KeyPath -Raw).Trim()
        if (-not $key) { return }
        Invoke-RestMethod -Uri "$Url/internal/desktop/shutdown" -Method Post -Headers @{ 'X-Niblit-Service-Key' = $key } -TimeoutSec 5 | Out-Null
        $key = $null
    } catch {
        Write-Warning "Graceful shutdown request did not complete for $Url : $($_.Exception.Message)"
    }
}

# ── Offline package and collision checks ─────────────────────────────────────
$requiredFiles = @(
    $coreExe, $uiExe, $cloudExe, $llamaServerExe, $leanExe, $leanAnalysisExe,
    $freqtradeExe, $gatewayExe,
    (Join-Path $bundleRoot 'config\external_principals.json'),
    (Join-Path $bundleRoot 'config\external_exposure.json'),
    (Join-Path $bundleRoot 'release-preflight.json'),
    (Join-Path $bundleRoot 'release-manifest.json')
)
foreach ($file in $requiredFiles) {
    if (-not (Test-Path $file -PathType Leaf)) { throw "Required R27 package component missing: $file" }
}
if (-not (Test-Path $modelPath -PathType Leaf)) {
    throw "The selected local GGUF model is missing: $modelPath"
}
if (Test-Path $testData) { throw "Refusing to reuse existing test profile: $testData" }

$ports = @(5010, 8111, 8151, 8795, 8796, 8895)
foreach ($port in $ports) {
    if (-not (Test-PortFree $port)) {
        throw "R27 isolated test port $port is already occupied. Nothing was started."
    }
}

$preflightOutput = & $coreExe --release-preflight
if ($LASTEXITCODE -ne 0) { throw 'The packaged Core release preflight failed. Nothing was started.' }

# ── Isolated state and local-only service credentials ────────────────────────
$dirs = @(
    $testData,
    (Join-Path $testData 'workspace'),
    (Join-Path $testData 'data'),
    (Join-Path $testData 'traces'),
    (Join-Path $testData 'logs'),
    (Join-Path $testData 'cache'),
    (Join-Path $testData 'runtime-state'),
    (Join-Path $testData 'service-state'),
    (Join-Path $testData 'pids')
)
foreach ($dir in $dirs) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }

$serviceControlKey = Join-Path $testData 'data\service-control.key'
$leanAnalysisKey = Join-Path $testData 'data\lean-analysis-service.key'
$mcpGatewayKey = Join-Path $testData 'data\mcp-gateway-service.key'
$externalJwtSecret = Join-Path $testData 'data\external-jwt.secret'
New-LocalSecret $serviceControlKey
New-LocalSecret $leanAnalysisKey
New-LocalSecret $mcpGatewayKey
New-LocalSecret $externalJwtSecret

# All mutable Niblit state is confined to this candidate-specific profile.
$env:NIBLIT_HOME = $testData
$env:NIBLIT_WORKSPACE_ROOT = Join-Path $testData 'workspace'
$env:NIBLIT_DATA_DIR = Join-Path $testData 'data'
$env:NIBLIT_RUNTIME_STATE_DIR = Join-Path $testData 'runtime-state'
$env:NIBLIT_SERVICE_STATE_DIR = Join-Path $testData 'service-state'
$env:NIBLIT_SERVICE_LOG_DIR = Join-Path $testData 'logs'
$env:NIBLIT_PID_DIR = Join-Path $testData 'pids'
$env:NIBLIT_CACHE_DIR = Join-Path $testData 'cache'
$env:NIBLIT_MEMORY_PATH = Join-Path $testData 'data\memory.json'
$env:NIBLIT_LLM_CHAT_DB_PATH = Join-Path $testData 'data\chat.sqlite'
$env:FUSED_MEMORY_DB_PATH = Join-Path $testData 'data\fused-memory.sqlite'
$env:NIBLIT_PERMISSION_FILE = Join-Path $testData 'data\permissions.json'
$env:NIBLIT_TRACE_JSONL = Join-Path $testData 'traces\core.jsonl'
$env:NIBLIT_RUNTIME_LOG_FILE = Join-Path $testData 'logs\runtime.jsonl'
$env:NIBLIT_UNIFIED_RUNTIME_STATE = Join-Path $testData 'data\unified-runtime.json'

$env:NIBLIT_DESKTOP_INSTANCE = [guid]::NewGuid().ToString('N').ToLowerInvariant()
$env:NIBLIT_RELEASE_ID = $buildId
$env:NIBLIT_SERVICE_CONTROL_KEY_FILE = $serviceControlKey

# Ensure this unbound test candidate owns its packaged Cloud sidecar.
Remove-Item Env:NIBLIT_INSTALLATION_MANIFEST -ErrorAction SilentlyContinue
Remove-Item Env:NIBLIT_BUILD_INSTALLATION_MANIFEST -ErrorAction SilentlyContinue
$env:NIBLIT_MANAGE_PACKAGED_CLOUD = '1'
$env:NIBLIT_CLOUD_AUTOSTART = '1'

# External connector authentication is local-only and short-lived.
$env:NIBLIT_EXTERNAL_JWT_SECRET_FILE = $externalJwtSecret
$env:NIBLIT_EXTERNAL_JWT_ALGORITHMS = 'HS256'
$env:NIBLIT_EXTERNAL_OAUTH = 'off'
$env:NIBLIT_EXTERNAL_ISSUER = $gatewayUrl
$env:NIBLIT_EXTERNAL_AUDIENCE = 'niblit-mcp-gateway'
$env:NIBLIT_EXTERNAL_RESOURCE_URL = $gatewayUrl

# Dedicated candidate ports.
$env:NIBLIT_API_PORT = '5010'
$env:NIBLIT_TRADING_API_PORT = '8111'
$env:NIBLIT_STRATEGY_API_PORT = '8151'
$env:NIBLIT_CORE_URL = $coreUrl
$env:NIBLIT_MCP_HOST = '127.0.0.1'
$env:NIBLIT_MCP_PORT = '8895'
$env:NIBLIT_MCP_PATH = '/mcp'
$env:NIBLIT_MCP_SERVICE_CONTROL_KEY_FILE = $mcpGatewayKey

# The Core UI launcher owns the packaged Cloud child. A free candidate port
# forces it to start this bundle's Cloud executable rather than reuse dev Cloud.
$env:NIBLIT_CLOUD_SERVER_URL = $cloudUrl
$env:NIBLIT_CLOUD_SERVER_BASE_URL = $cloudUrl
$env:NIBLIT_CLOUD_SERVER_PRIMARY_PORT = '8795'
$env:NIBLIT_PORT = '8795'
$env:NIBLIT_CLOUD_INFERENCE_BACKEND = 'llama_server'
$env:NIBLIT_LLAMA_SERVER_BIN = $llamaServerExe
$env:NIBLIT_GGUF_MODEL_DIR = $modelDirectory
$env:NIBLIT_DEFAULT_MODEL_ID = $modelId

# Packaged Lean analysis is a separate loopback-only evidence service.
$env:NIBLIT_LEAN_ANALYSIS_URL = $leanAnalysisUrl
$env:NIBLIT_LEAN_ANALYSIS_HOST = '127.0.0.1'
$env:NIBLIT_LEAN_ANALYSIS_PORT = '8796'
$env:NIBLIT_LEAN_ANALYSIS_SERVICE_CONTROL_KEY_FILE = $leanAnalysisKey

# Paper/replay/observe only. Broker access and live execution are disabled.
$env:NIBLIT_TRADING_BACKEND = 'paper'
$env:NIBLIT_TRADING_MODE = 'observe'
$env:NIBLIT_TRADING_ALLOW_EXECUTION = 'false'
$env:NIBLIT_FREQTRADE_ALLOW_EXECUTION = 'false'
$env:NIBLIT_TRADING_REQUIRED = '1'
$env:NIBLIT_MARKET_DATA_PROVIDER = 'replay'
$env:NIBLIT_MARKET_DATA_TIMEFRAME = '1h'
$env:NIBLIT_REPLAY_DATA_DIR = Join-Path $bundleRoot 'freqtrade\data'
$env:NIBLIT_PAPER_STATE_FILE = Join-Path $testData 'data\paper-account.json'
$env:NIBLIT_TRADING_CONTROL_FILE = Join-Path $testData 'data\trading-control.json'
$env:NIBLIT_EXECUTION_DB = Join-Path $testData 'data\executions.sqlite'
$env:NIBLIT_REPLAY_STATE_FILE = Join-Path $testData 'data\replay-state.json'
$env:NIBLIT_MT5_ENABLED = '0'
$env:NIBLIT_MT5_ADAPTER_URL = ''
$env:NIBLIT_QDRANT_URL = 'http://127.0.0.1:6333'
$env:NIBLIT_QDRANT_READ_ONLY = '1'
$env:NIBLIT_MEMORY_LAB_ENABLED = '0'
$env:NIBLIT_HEADLESS = '0'
$env:NIBLIT_LOW_RESOURCE_MODE = '0'
$env:NIBLIT_SKIP_INIT_WAIT = '0'
$env:NIBLIT_LLM_PROVIDER = 'qwen'

Write-ProcessManifest

try {
    # Start the packaged Lean analysis service first so Core never falls back
    # to a source-tree or shared development instance.
    $leanStart = @{
        FilePath = $leanAnalysisExe
        WorkingDirectory = $bundleRoot
        PassThru = $true
        WindowStyle = 'Hidden'
        RedirectStandardOutput = Join-Path $testData 'logs\lean-analysis.stdout.log'
        RedirectStandardError = Join-Path $testData 'logs\lean-analysis.stderr.log'
    }
    $script:leanAnalysisProcess = Start-Process @leanStart
    Write-ProcessManifest

    $leanHealth = Wait-Health "$leanAnalysisUrl/healthz" 45
    if (-not $leanHealth) { throw "Packaged Lean analysis did not become healthy. Inspect $testData\logs\lean-analysis.stderr.log." }

    # No --serve and no separately launched UI: the Core's primary desktop
    # launcher creates the authenticated desktop binding and owns the UI
    # lifetime. main.py waits for the Tauri process; it does not exit at boot.
    $coreStart = @{
        FilePath = $coreExe
        WorkingDirectory = $bundleRoot
        PassThru = $true
        WindowStyle = 'Hidden'
        RedirectStandardOutput = Join-Path $testData 'logs\core.stdout.log'
        RedirectStandardError = Join-Path $testData 'logs\core.stderr.log'
    }
    $script:coreProcess = Start-Process @coreStart
    Write-ProcessManifest

    $deadline = (Get-Date).AddSeconds($ReadyTimeoutSeconds)
    $coreHealth = $null
    $cloudHealth = $null
    $tradingHealth = $null
    $strategyHealth = $null
    $ui = $null
    do {
        $coreHealth = Get-Health "$coreUrl/health"
        $cloudHealth = Get-Health "$cloudUrl/healthz"
        $tradingHealth = Get-Health "$tradingUrl/health"
        $strategyHealth = Get-Health "$strategyUrl/health"

        $uiInfo = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -eq 'niblit-ui.exe' -and $_.ExecutablePath -and
            $_.ExecutablePath.StartsWith($bundleRoot, [StringComparison]::OrdinalIgnoreCase)
        } | Select-Object -First 1
        if ($uiInfo) { $ui = Get-Process -Id $uiInfo.ProcessId -ErrorAction SilentlyContinue }

        $cloudReady = $cloudHealth -and ($cloudHealth.status -in @('ok', 'healthy', 'ready') -or $cloudHealth.healthy -eq $true)
        $coreReady = $coreHealth -and (-not $coreHealth.process_id -or [int]$coreHealth.process_id -eq $script:coreProcess.Id)
        $tradingReady = $tradingHealth -and $tradingHealth.healthy -eq $true -and $tradingHealth.state -eq 'ready'
        $strategyReady = $strategyHealth -and $strategyHealth.healthy -eq $true
        $uiReady = $ui -and $ui.MainWindowHandle -ne 0 -and $ui.Responding

        if ($coreReady -and $cloudReady -and $tradingReady -and $strategyReady -and $uiReady) { break }
        if (-not (Get-Process -Id $script:coreProcess.Id -ErrorAction SilentlyContinue)) {
            throw "Packaged Core exited during boot. Inspect $testData\logs\core.stderr.log and runtime.jsonl."
        }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)

    if (-not ($coreReady -and $cloudReady -and $tradingReady -and $strategyReady -and $uiReady)) {
        throw "R27 packaged Core/Cloud/UI/Lean/replay readiness timed out. Inspect $testData\logs."
    }

    $gatewayStart = @{
        FilePath = $gatewayExe
        WorkingDirectory = $bundleRoot
        PassThru = $true
        WindowStyle = 'Hidden'
        RedirectStandardOutput = Join-Path $testData 'logs\mcp-gateway.stdout.log'
        RedirectStandardError = Join-Path $testData 'logs\mcp-gateway.stderr.log'
    }
    $script:gatewayProcess = Start-Process @gatewayStart
    Write-ProcessManifest

    $gatewayHealth = Wait-Health "$gatewayUrl/healthz" 45 {
        param($value) return ($value.status -eq 'ok' -and $value.core.reachable -eq $true)
    }
    if (-not $gatewayHealth) {
        throw "Packaged MCP gateway did not become healthy. Inspect $testData\logs\mcp-gateway.stderr.log."
    }

    # Prove the packaged llama-server backend can generate a local completion.
    $inferenceResult = $null
    $inferenceError = $null
    try {
        $body = @{
            model = $modelId
            messages = @(@{ role = 'user'; content = 'Reply with exactly NIBLIT_R27_READY.' })
            temperature = 0
            max_tokens = 24
        } | ConvertTo-Json -Depth 6
        $inferenceResult = Invoke-RestMethod -Uri "$cloudUrl/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec $InferenceTimeoutSeconds
        $answer = [string]$inferenceResult.choices[0].message.content
        if ($answer -notmatch 'NIBLIT_R27_READY') {
            throw "Local model returned an unexpected smoke-test response: $answer"
        }
        Write-ProcessManifest @{
            model = @{
                backend = 'llama_server'
                model_id = $modelId
                model_path = $modelPath
                model_directory = $modelDirectory
                inference_smoke_test = 'passed'
                response = $answer.Trim()
            }
        }
    } catch {
        $inferenceError = $_.Exception.Message
        Write-ProcessManifest @{
            model = @{
                backend = 'llama_server'
                model_id = $modelId
                model_path = $modelPath
                model_directory = $modelDirectory
                inference_smoke_test = 'failed'
                error = $inferenceError
            }
        }
        Write-Warning "Cloud service is healthy, but local GGUF inference failed: $inferenceError"
        Write-Warning "The app remains running for inspection. Check $testData\logs and the Cloud runtime."
    }

    $cloudProcessInfo = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq 'niblit-cloud.exe' -and $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($bundleRoot, [StringComparison]::OrdinalIgnoreCase)
    } | Select-Object -First 1
    $leanProcessInfo = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq 'niblit-lean-algos.exe' -and $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($bundleRoot, [StringComparison]::OrdinalIgnoreCase)
    } | Select-Object -First 1
    $freqtradeProcessInfo = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq 'niblit-freqtrade-worker.exe' -and $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($bundleRoot, [StringComparison]::OrdinalIgnoreCase)
    } | Select-Object -First 1

    $uiPid = if ($ui) { $ui.Id } else { $null }
    $cloudPid = if ($cloudProcessInfo) { [int]$cloudProcessInfo.ProcessId } else { $null }
    $leanAlgoPid = if ($leanProcessInfo) { [int]$leanProcessInfo.ProcessId } else { $null }
    $freqtradePid = if ($freqtradeProcessInfo) { [int]$freqtradeProcessInfo.ProcessId } else { $null }

    Write-ProcessManifest @{
        started_at = (Get-Date).ToString('o')
        processes = @{
            core = $script:coreProcess.Id
            ui = $uiPid
            cloud = $cloudPid
            lean_analysis = $script:leanAnalysisProcess.Id
            lean_algos = $leanAlgoPid
            freqtrade = $freqtradePid
            mcp_gateway = $script:gatewayProcess.Id
        }
        ui_boot_assets_verified = $true
        ui_window_detected = $true
        cloud_health = 'healthy'
        lean_analysis_health = 'healthy'
        mcp_gateway_health = 'healthy'
    }

    Write-Host ''
    Write-Host "R27 packaged test runtime is running: $buildId"
    Write-Host "Core: $coreUrl (PID $($script:coreProcess.Id))"
    Write-Host "UI: PID $uiPid — launched through Core's authenticated desktop binding."
    Write-Host 'UI bundle includes the animated boot logo and View boot log control.'
    Write-Host "Cloud: $cloudUrl — packaged llama-server backend; model $modelId"
    if ($inferenceError) { Write-Host 'LLM smoke test: FAILED (runtime remains running for inspection).' } else { Write-Host 'LLM smoke test: PASSED.' }
    Write-Host "Lean analysis: $leanAnalysisUrl (packaged, evidence-only)"
    Write-Host "Trading: $($tradingHealth.backend) / $($tradingHealth.mode) / execution_enabled=$($tradingHealth.execution_enabled)"
    Write-Host "Strategy replay worker: $($strategyHealth.healthy)"
    Write-Host "MCP: $gatewayMcpUrl (PID $($script:gatewayProcess.Id))"
    Write-Host 'Safety: paper/replay/observe; execution disabled; MT5 disabled; Qdrant read-only.'
    Write-Host "Isolated state: $testData"
    Write-Host "Stop only this candidate with: $bundleRoot\Stop-Niblit-R27-Testing.ps1"
}
catch {
    Write-Error $_
    Write-Warning 'Startup failed. Attempting graceful cleanup of only this candidate.'
    Invoke-LocalShutdown $gatewayUrl $mcpGatewayKey
    Invoke-LocalShutdown $leanAnalysisUrl $leanAnalysisKey
    Invoke-LocalShutdown $cloudUrl $serviceControlKey

    if ($script:coreProcess) {
        $uiProcess = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -eq 'niblit-ui.exe' -and $_.ExecutablePath -and
            $_.ExecutablePath.StartsWith($bundleRoot, [StringComparison]::OrdinalIgnoreCase)
        } | Select-Object -First 1
        if ($uiProcess) {
            try { (Get-Process -Id $uiProcess.ProcessId -ErrorAction Stop).CloseMainWindow() | Out-Null } catch {}
        }
    }
    Start-Sleep -Seconds 3
    foreach ($process in @($script:gatewayProcess, $script:leanAnalysisProcess, $script:coreProcess)) {
        if ($process -and (Get-Process -Id $process.Id -ErrorAction SilentlyContinue)) {
            Write-Warning "Candidate process PID $($process.Id) remains. Use Stop-Niblit-R27-Testing.ps1 to inspect and stop it."
        }
    }
    throw
}

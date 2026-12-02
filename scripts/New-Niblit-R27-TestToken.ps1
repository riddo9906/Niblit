[CmdletBinding()]
param(
    [ValidateSet('freebuff.agent','freebuff.engineering_operator','chatgpt.user')]
    [string]$Principal = 'freebuff.agent',
    [ValidateRange(60, 3600)]
    [int]$TtlSeconds = 900,
    [string]$BuildId = 'r27-mcp-20261129-02'
)

$ErrorActionPreference = 'Stop'
$testData = Join-Path $env:LOCALAPPDATA "Niblit\testing-$BuildId"
$manifestPath = Join-Path $testData 'processes.json'
$secretPath = Join-Path $testData 'data\external-jwt.secret'
$coreSource = 'D:\NiblitAIOS\repositories\Niblit'
$python = 'C:\Python314\python.exe'
$gatewayHealthUrl = 'http://127.0.0.1:8895/healthz'

if (-not (Test-Path $manifestPath -PathType Leaf)) {
    throw "R27 test runtime is not started: $manifestPath"
}
if (-not (Test-Path $secretPath -PathType Leaf)) {
    throw 'R27 test runtime signing key is missing.'
}
if (-not (Test-Path $python -PathType Leaf)) {
    throw "Python interpreter not found: $python"
}

$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.build_id -ne $BuildId) {
    throw "Build ID mismatch in process manifest. Expected $BuildId, found $($manifest.build_id)."
}
try {
    $gatewayHealth = Invoke-RestMethod -Uri $gatewayHealthUrl -TimeoutSec 5
} catch {
    throw 'The packaged MCP gateway is not healthy. Start the R27 test runtime first.'
}
if ($gatewayHealth.status -ne 'ok' -or $gatewayHealth.core.reachable -ne $true) {
    throw 'The packaged MCP gateway cannot reach the candidate Core API.'
}

$env:NIBLIT_EXTERNAL_JWT_SECRET_FILE = $secretPath
$env:NIBLIT_EXTERNAL_OAUTH = 'off'
$env:NIBLIT_EXTERNAL_ISSUER = 'http://127.0.0.1:8895'
$env:NIBLIT_EXTERNAL_AUDIENCE = 'niblit-mcp-gateway'
$env:NIBLIT_EXTERNAL_RESOURCE_URL = 'http://127.0.0.1:8895'
$env:PYTHONPATH = $coreSource

$code = "from modules.external_identity import issue_token; print(issue_token('$Principal', ttl_seconds=$TtlSeconds))"
$token = (& $python -c $code | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or -not $token) {
    throw 'Niblit refused to issue the local test credential.'
}

Set-Clipboard -Value $token
$token = $null
Write-Host "A $TtlSeconds-second token for '$Principal' was copied to the clipboard."
Write-Host 'Default freebuff.agent is read-only. Engineering actions require the separate operator principal and Niblit approval gates.'
Write-Host 'Paste it only into the local Freebuff MCP connection. Never add it to source control, logs or chat.'

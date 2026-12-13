[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Import-Module (Join-Path $PSScriptRoot 'NiblitRuntimeDescriptor.psm1') -Force

# Ports and routes come from the one descriptor. Nothing here repeats them.
$core = Get-NiblitService -Name 'core'
$adapter = Get-NiblitService -Name 'mt5_adapter'
$adapterUri = [uri]$adapter.health_url
$adapterHost = $adapterUri.Host
$adapterPort = [int]$adapterUri.Port
$python = 'D:\NiblitAIOS\toolchains\mt5-adapter\Scripts\python.exe'
$state = 'D:\NiblitAIOS\r24-evidence\mt5-adapter'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The isolated Python 3.10 MT5 adapter interpreter is missing.'
}
New-Item -ItemType Directory -Force -Path $state | Out-Null

$coreProcesses = @(Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -eq 'C:\Python314\python.exe' -and
    $_.CommandLine -match '(?i)-m\s+uvicorn\s+server:app' -and
    $_.CommandLine -match ('(?i)--port\s+' + [regex]::Escape([string]$core.port))
})
if ($coreProcesses.Count -ne 1) {
    throw "Expected exactly one verified Core process on port $($core.port); found $($coreProcesses.Count)."
}

$existing = @(Get-NetTCPConnection -State Listen -LocalPort $adapterPort -ErrorAction SilentlyContinue)
if ($existing.Count -gt 0) {
    throw "Port $adapterPort is already occupied; refusing to replace or restart its listener."
}

# The runtime descriptor is the durable record of the adapter's terminal. Read
# it here so a restart uses the same terminal, and refuse when a value typed
# into this shell disagrees with it.
$env:NIBLIT_RUNTIME_DESCRIPTOR = Get-NiblitDescriptorPath
if (-not (Test-Path -LiteralPath $env:NIBLIT_RUNTIME_DESCRIPTOR -PathType Leaf)) {
    throw "Runtime descriptor not found: $env:NIBLIT_RUNTIME_DESCRIPTOR"
}
$descriptor = Get-NiblitDescriptor
$declared = [string]$descriptor.mt5_adapter.env.NIBLIT_MT5_TERMINAL
if ([string]::IsNullOrWhiteSpace($declared)) {
    throw 'Descriptor mt5_adapter.env.NIBLIT_MT5_TERMINAL is missing.'
}
if ($env:NIBLIT_MT5_TERMINAL -and
        ([IO.Path]::GetFullPath($env:NIBLIT_MT5_TERMINAL) -ne [IO.Path]::GetFullPath($declared))) {
    throw 'NIBLIT_MT5_TERMINAL in the environment disagrees with the descriptor; refusing to start.'
}
$env:NIBLIT_MT5_TERMINAL = $declared

$env:NIBLIT_MT5_ADAPTER_HOST = $adapterHost
$env:NIBLIT_MT5_ADAPTER_PORT = [string]$adapterPort
$env:NIBLIT_MT5_ADAPTER_STATE = $state
$env:NIBLIT_MT5_CORE_PID = [string]$coreProcesses[0].ProcessId
$env:NIBLIT_MT5_CORE_EXECUTABLE = [string]$coreProcesses[0].ExecutablePath
$env:NIBLIT_MT5_ADAPTER_QUIET = '1'

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$stdout = Join-Path $state "adapter-$stamp.stdout.log"
$stderr = Join-Path $state "adapter-$stamp.stderr.log"
$launcher = Start-Process -FilePath $python -ArgumentList @('-B', 'services/mt5_adapter/app.py') -WorkingDirectory $repo -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden -PassThru

$deadline = (Get-Date).AddSeconds(15)
$listener = $null
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 300
    $listener = Get-NetTCPConnection -State Listen -LocalPort $adapterPort -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalAddress -eq $adapterHost } |
        Select-Object -First 1
    if ($listener) { break }
    if ($launcher.HasExited) { break }
}
if (-not $listener) {
    if (-not $launcher.HasExited) { Stop-Process -Id $launcher.Id -Force -ErrorAction SilentlyContinue }
    throw "MT5 adapter did not bind to ${adapterHost}:${adapterPort}. Inspect $stderr."
}
$owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
if (-not $owner -or $owner.CommandLine -notmatch 'services[/\\]mt5_adapter[/\\]app.py') {
    throw "Port $adapterPort is not owned by the expected MT5 adapter entrypoint."
}
[pscustomobject]@{
    status = 'started'
    listener_pid = [int]$listener.OwningProcess
    core_authorized_pid = [int]$coreProcesses[0].ProcessId
    bind = "${adapterHost}:${adapterPort}"
    health = $adapter.health_url
    python_runtime = '3.10'
    stdout_log = $stdout
    stderr_log = $stderr
} | Format-List

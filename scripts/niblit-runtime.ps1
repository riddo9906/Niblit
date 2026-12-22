<#
.SYNOPSIS
    Persistent Niblit runtime supervisor.

.DESCRIPTION
    Starts, stops and verifies every managed Niblit service from one declaration:
    config/runtime.r23.json, which is the authoritative dependency graph.

    - The descriptor is validated before anything starts: unique names,
      resolvable depends_on references, no self-dependency and no cycles.
    - Start order is the topological order of that graph; stop order is its
      reverse. start, stop and doctor all use the same function, so they cannot
      disagree about ordering.
    - Each managed service is started with only its own declared environment.
      The supervisor's own environment is restored immediately afterwards, so
      one service's settings never leak into the next.
    - Process identity is recorded (PID + identity JSON) and doctor compares the
      recorded PID with the actual port listener. A healthy endpoint served by
      an unrecorded process is a mismatch, not a pass.
    - Services declared external (mt5_adapter, qdrant, freqtrade, ui_dev) are
      probed and reported as external. The supervisor never claims ownership.

    Secrets are read from D:/NiblitAIOS/secrets (outside every repository), one
    file per secret, and are never written to configuration or to a log.

.PARAMETER Action
    start | stop | restart | status | health | diagnostics | doctor

.PARAMETER Service
    all, or any service declared with "kind": "managed" in the descriptor
    (cloud, lean, lean_trading_runtime, core).

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 restart
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('start', 'stop', 'restart', 'status', 'health', 'diagnostics', 'doctor', 'repair', 'validate')]
    [string]$Action = 'status',

    [Parameter(Position = 1)]
    [string]$Service = 'all',

    [switch]$JsonOutput
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
# The live descriptor is authoritative. NIBLIT_RUNTIME_CONFIG points the same
# supervisor at an alternative descriptor so the graph validator can be proved
# against deliberately invalid input without editing the real declaration.
$ConfigPath = if ($env:NIBLIT_RUNTIME_CONFIG) { $env:NIBLIT_RUNTIME_CONFIG } else { Join-Path $RepoRoot 'config/runtime.r23.json' }

function Get-RuntimeConfig {
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        throw "Runtime configuration not found: $ConfigPath"
    }
    return Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
}

$Config = Get-RuntimeConfig
$StateDir = $Config.state_directory
$LogDir = $Config.logs_directory
New-Item -ItemType Directory -Force -Path $StateDir, $LogDir | Out-Null

# Service-to-service secrets live outside every repository, one file per
# secret, never in config/runtime.r23.json and never in a log. A missing file
# leaves the variable unset, which the services treat as fail-closed.
$SecretsDir = Join-Path (Split-Path -Parent (Split-Path -Parent $RepoRoot)) 'secrets'

# â”€â”€ Dependency graph â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

function Get-DependencyOrder {
    <#
        Validate $Config.dependencies and return its topological order.

        Validation here is the gate for start, stop and doctor alike: a
        duplicate name, an unresolvable reference or a cycle is a hard error,
        never a silently ignored field. Declaration order breaks ties so the
        resulting order is reproducible between runs.
    #>
    $entries = [ordered]@{}
    foreach ($dep in $Config.dependencies) {
        $name = [string]$dep.name
        if (-not $name) { throw 'Runtime descriptor contains a dependency without a name.' }
        if ($entries.Contains($name)) { throw "Duplicate dependency name in runtime descriptor: $name" }
        $entries[$name] = $dep
    }
    $names = @($entries.Keys)

    $pending = @{}
    foreach ($name in $names) { $pending[$name] = @() }
    foreach ($name in $names) {
        foreach ($needed in @($entries[$name].depends_on)) {
            if (-not $needed) { continue }
            $needed = [string]$needed
            if ($needed -eq $name) { throw "Dependency '$name' declares itself in depends_on." }
            if (-not $entries.Contains($needed)) { throw "Dependency '$name' depends on unknown entry '$needed'." }
            $pending[$name] += $needed
        }
    }

    $order = @()
    while ($order.Count -lt $names.Count) {
        $progress = $false
        foreach ($name in $names) {
            if ($order -contains $name) { continue }
            $blockers = @($pending[$name] | Where-Object { $order -notcontains $_ })
            if ($blockers.Count -eq 0) {
                $order += $name
                $progress = $true
            }
        }
        if (-not $progress) {
            $stuck = @($names | Where-Object { $order -notcontains $_ })
            throw ("Dependency cycle detected among: " + ($stuck -join ', '))
        }
    }
    # Callers collect with @(...); returning the array unrolled keeps
    # `foreach ($name in ...)` and `-contains` operating on names, not on a
    # single nested array.
    return $order
}

function Get-ManagedServiceNames {
    <#
        Managed services in dependency order. A dependency declared managed must
        have a matching configuration block, otherwise it has no way to start.
    #>
    $names = @()
    foreach ($name in (Get-DependencyOrder)) {
        $dep = @($Config.dependencies | Where-Object { $_.name -eq $name })[0]
        if ([string]$dep.kind -ne 'managed') { continue }
        if (-not ($Config.PSObject.Properties.Name -contains $name)) {
            throw "Dependency '$name' is declared managed but the descriptor has no '$name' configuration block."
        }
        $names += $name
    }
    return $names
}

function Test-RuntimeDescriptor {
    $order = @(Get-DependencyOrder)
    $ports = @{}
    foreach ($name in $order) {
        $dep = @($Config.dependencies | Where-Object { $_.name -eq $name })[0]
        if ([string]$dep.kind -notin @('managed', 'external')) {
            throw "Dependency '$name' has unsupported kind '$($dep.kind)'."
        }
        if ($null -eq $dep.required -or $dep.required -isnot [bool]) {
            throw "Dependency '$name' must declare required as a boolean."
        }
        $uri = $null
        if (-not [Uri]::TryCreate([string]$dep.url, [UriKind]::Absolute, [ref]$uri) -or
            $uri.Scheme -notin @('http', 'https') -or -not $uri.IsLoopback) {
            throw "Dependency '$name' must declare an absolute loopback HTTP(S) health URL."
        }
        if ($uri.Port -lt 1 -or $uri.Port -gt 65535) { throw "Dependency '$name' has invalid health port." }
        if ($ports.ContainsKey([string]$uri.Port)) {
            throw "Dependencies '$name' and '$($ports[[string]$uri.Port])' share health port $($uri.Port)."
        }
        $ports[[string]$uri.Port] = $name
        if ([string]$dep.kind -ne 'managed') { continue }
        if (-not ($Config.PSObject.Properties.Name -contains $name)) {
            throw "Managed dependency '$name' has no service configuration block."
        }
        $svc = $Config.$name
        foreach ($field in @('directory', 'python', 'port', 'health_url', 'ready_timeout_seconds')) {
            if (-not $svc.PSObject.Properties.Name.Contains($field) -or $null -eq $svc.$field -or [string]$svc.$field -eq '') {
                throw "Managed service '$name' is missing required field '$field'."
            }
        }
        if ([int]$svc.port -ne $uri.Port -or [string]$svc.health_url -ne [string]$dep.url) {
            throw "Managed service '$name' port/health_url differs from its dependency contract."
        }
        if (-not (Test-Path -LiteralPath ([string]$svc.directory) -PathType Container)) {
            throw "Managed service '$name' directory does not exist: $($svc.directory)"
        }
        if (-not ($svc.PSObject.Properties.Name -contains 'module' -and $svc.module) -and
            -not ($svc.PSObject.Properties.Name -contains 'entrypoint' -and $svc.entrypoint)) {
            throw "Managed service '$name' must declare module or entrypoint."
        }
        if (-not ($svc.PSObject.Properties.Name -contains 'module' -and $svc.module) -and
            $svc.PSObject.Properties.Name -contains 'entrypoint' -and $svc.entrypoint) {
            $entry = Join-Path ([string]$svc.directory) ([string]$svc.entrypoint)
            if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) {
                throw "Managed service '$name' entrypoint is missing: $entry"
            }
        }
        if ($svc.PSObject.Properties.Name -contains 'host' -and [string]$svc.host -notin @('127.0.0.1', '::1')) {
            throw "Managed service '$name' must bind to loopback, not '$($svc.host)'."
        }
        if ([int]$svc.ready_timeout_seconds -lt 1 -or [int]$svc.ready_timeout_seconds -gt 900) {
            throw "Managed service '$name' ready_timeout_seconds must be between 1 and 900."
        }
    }
    return $order
}

function Get-DependencyAncestors([string]$Name) {
    $ancestors = @()
    $frontier = @()
    $target = @($Config.dependencies | Where-Object { $_.name -eq $Name })[0]
    if ($target) { $frontier = @($target.depends_on | ForEach-Object { [string]$_ }) }
    while ($frontier.Count -gt 0) {
        $current = [string]$frontier[0]
        if ($frontier.Count -gt 1) { $frontier = @($frontier[1..($frontier.Count - 1)]) } else { $frontier = @() }
        if (-not $current -or $ancestors -contains $current) { continue }
        $ancestors += $current
        $dependency = @($Config.dependencies | Where-Object { $_.name -eq $current })[0]
        if ($dependency) { $frontier += @($dependency.depends_on | ForEach-Object { [string]$_ }) }
    }
    $order = @(Get-DependencyOrder)
    return @($order | Where-Object { $ancestors -contains $_ })
}

function Get-DependentServices([string]$Name) {
    $dependents = @()
    $changed = $true
    while ($changed) {
        $changed = $false
        foreach ($dep in $Config.dependencies) {
            $candidate = [string]$dep.name
            if ($dependents -contains $candidate -or $candidate -eq $Name) { continue }
            $needs = @($dep.depends_on | ForEach-Object { [string]$_ })
            if (($needs -contains $Name) -or @($needs | Where-Object { $dependents -contains $_ }).Count -gt 0) {
                $dependents += $candidate
                $changed = $true
            }
        }
    }
    return $dependents
}

function Assert-Scope([string]$Scope) {
    if ($Scope -eq 'all') { return }
    $managed = @(Get-ManagedServiceNames)
    if ($managed -notcontains $Scope) {
        throw "Unknown service '$Scope'. Managed services: all, $($managed -join ', ')"
    }
}

# â”€â”€ Small helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

function Get-ServiceSecret([string]$FileName) {
    $path = Join-Path $SecretsDir $FileName
    if (-not (Test-Path -LiteralPath $path)) { return '' }
    return (Get-Content -LiteralPath $path -Raw).Trim()
}

function Get-PidFile([string]$Name) { Join-Path $StateDir "$Name.pid" }

function Get-RecordedPid([string]$Name) {
    $file = Get-PidFile $Name
    if (-not (Test-Path -LiteralPath $file)) { return $null }
    $raw = (Get-Content -LiteralPath $file -Raw).Trim()
    $parsed = 0
    if (-not [int]::TryParse($raw, [ref]$parsed)) { return $null }
    return $parsed
}

function Test-ProcessAlive([int]$ProcessId) {
    if (-not $ProcessId) { return $false }
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    return [bool]$proc
}

function Get-ListeningPid([int]$Port) {
    try {
        $conn = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $conn) {
            $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
                Where-Object { $_.LocalAddress -in @('127.0.0.1', '0.0.0.0', '::1', '::') } |
                Select-Object -First 1
        }
        if ($conn) { return [int]$conn.OwningProcess }
    } catch {
        # Older hosts: fall back to netstat parsing for the same loopback port.
        $line = netstat -ano | Select-String -Pattern "127\.0\.0\.1:$Port\s+.*LISTENING" |
            Select-Object -First 1
        if ($line) {
            $parts = ($line.ToString() -split '\s+') | Where-Object { $_ }
            $last = $parts[-1]
            $parsed = 0
            if ([int]::TryParse($last, [ref]$parsed)) { return $parsed }
        }
    }
    return $null
}

function Test-HealthUrl([string]$Url, [int]$TimeoutSeconds = 4) {
    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSeconds
        return @{ ok = ($response.StatusCode -ge 200 -and $response.StatusCode -lt 300); status = $response.StatusCode; body = $response.Content }
    } catch {
        return @{ ok = $false; status = $null; body = $_.Exception.Message }
    }
}

function Get-ProcessEvidence([int]$ProcessId) {
    if (-not $ProcessId) { return $null }
    try {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction Stop
        if (-not $proc) { return $null }
        $bytes = [System.Text.Encoding]::UTF8.GetBytes([string]$proc.CommandLine)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try { $commandHash = ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '').ToLowerInvariant() }
        finally { $sha.Dispose() }
        return @{
            pid = [int]$proc.ProcessId
            executable_path = [string]$proc.ExecutablePath
            creation_date = [string]$proc.CreationDate
            command_line_sha256 = $commandHash
        }
    } catch {
        return $null
    }
}

function Test-ManagedIdentity([string]$Name, [int]$ListenerPid) {
    $recorded = Get-RecordedPid $Name
    if (-not $recorded -or -not $ListenerPid) {
        return @{ ok = $false; recorded = $recorded; listener = $ListenerPid; reason = 'pid_or_listener_mismatch' }
    }

    # On Windows, the venv Python launcher can spawn the actual interpreter as
    # a direct child (for example, multiprocessing/Uvicorn worker startup).
    # Keep the supervisor-owned root PID as the lifecycle authority; accept
    # only a direct Python child with the identical declared command line.
    # This preserves Stop-ProcessTree's root -> child ownership contract and
    # avoids rewriting the PID file to a worker and orphaning its parent.
    $listenerIsManagedChild = $false
    if ($recorded -ne $ListenerPid) {
        $rootProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$recorded" -ErrorAction SilentlyContinue
        $listenerProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$ListenerPid" -ErrorAction SilentlyContinue
        if (-not $rootProcess -or -not $listenerProcess -or
            [int]$listenerProcess.ParentProcessId -ne $recorded -or
            [string]$listenerProcess.Name -notmatch '^python(w)?[.]exe$' -or
            [string]$listenerProcess.CommandLine -cne [string]$rootProcess.CommandLine) {
            return @{ ok = $false; recorded = $recorded; listener = $ListenerPid; reason = 'pid_or_listener_mismatch' }
        }
        $listenerIsManagedChild = $true
    }

    $identityPath = Join-Path $StateDir "$Name.identity.json"
    if (-not (Test-Path -LiteralPath $identityPath)) {
        return @{ ok = $false; recorded = $recorded; listener = $ListenerPid; reason = 'identity_record_missing' }
    }
    try { $expected = Get-Content -LiteralPath $identityPath -Raw | ConvertFrom-Json }
    catch { return @{ ok = $false; recorded = $recorded; listener = $ListenerPid; reason = 'identity_record_invalid' } }
    $actual = Get-ProcessEvidence $recorded
    if (-not $actual) {
        return @{ ok = $false; recorded = $recorded; listener = $ListenerPid; reason = 'process_evidence_unavailable' }
    }
    if ([int]$expected.pid -ne $actual.pid -or
        [string]$expected.creation_date -ne [string]$actual.creation_date -or
        [string]$expected.command_line_sha256 -ne [string]$actual.command_line_sha256 -or
        [string]$expected.executable_path -ine [string]$actual.executable_path) {
        return @{ ok = $false; recorded = $recorded; listener = $ListenerPid; reason = 'process_identity_changed' }
    }
    return @{
        ok = $true; recorded = $recorded; listener = $ListenerPid
        reason = $(if ($listenerIsManagedChild) { 'verified_managed_child_listener' } else { 'verified' })
    }
}

function Repair-ManagedServiceIdentity([string]$Name) {
    $svc = $Config.$Name
    if (-not $svc) { throw "No configuration block for managed service '$Name'." }
    $listener = Get-ListeningPid -Port ([int]$svc.port)
    if (-not $listener) { throw "Cannot reconcile '$Name': no listener exists on port $($svc.port)." }
    $recorded = Get-RecordedPid $Name
    if ($recorded -and $recorded -ne $listener -and (Test-ProcessAlive $recorded)) {
        throw "Cannot reconcile '$Name': the supervisor-owned root PID $recorded is still alive; refusing to replace its lifecycle record with listener PID $listener."
    }
    $probe = Test-HealthUrl -Url ([string]$svc.health_url) -TimeoutSeconds 5
    if (-not $probe.ok) { throw "Cannot reconcile '$Name': its declared health endpoint is not ready." }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$listener" -ErrorAction Stop
    if (-not $proc -or [string]$proc.Name -notmatch '^python(w)?\.exe$') { throw "Cannot reconcile '$Name': listener PID $listener is not a Python service process." }
    $command = [string]$proc.CommandLine
    $launcher = [string]$svc.python
    $launcherForms = @($launcher, $launcher.Replace('/', '\'), $launcher.Replace('\', '/')) | Select-Object -Unique
    $launcherMatched = $false
    foreach ($form in $launcherForms) {
        if ($command.StartsWith(('"' + $form + '"'), [StringComparison]::OrdinalIgnoreCase)) { $launcherMatched = $true; break }
    }
    if (-not $launcherMatched) {
        # A bare 'python' declaration is resolved by PATH at launch time, so
        # compare executable names rather than demanding the bare token.
        $firstToken = $command.TrimStart('"').Split('"')[0]
        if ([IO.Path]::GetFileNameWithoutExtension($firstToken) -ieq [IO.Path]::GetFileNameWithoutExtension($launcher)) {
            $launcherMatched = $true
        }
    }
    if (-not $launcherMatched) { throw "Cannot reconcile '$Name': listener command does not start with its declared Python interpreter." }
    if ($svc.PSObject.Properties.Name -contains 'module' -and $svc.module) {
        foreach ($token in @('-m', 'uvicorn', [string]$svc.module, '--host', [string]$svc.host, '--port', [string]$svc.port)) {
            if ($command.IndexOf($token, [StringComparison]::OrdinalIgnoreCase) -lt 0) { throw "Cannot reconcile '$Name': listener command does not match its declared Uvicorn module contract." }
        }
    } elseif ($svc.PSObject.Properties.Name -contains 'entrypoint' -and $svc.entrypoint) {
        if ($command.IndexOf([string]$svc.entrypoint, [StringComparison]::OrdinalIgnoreCase) -lt 0) { throw "Cannot reconcile '$Name': listener command does not match its declared entrypoint." }
    } else { throw "Cannot reconcile '$Name': no supported launcher contract is declared." }
    $evidence = Get-ProcessEvidence -ProcessId $listener
    if (-not $evidence) { throw "Cannot reconcile '$Name': Windows process identity could not be captured." }
    $record = @{
        identity_version = 2; pid = [int]$listener; executable = $launcher
        executable_path = [string]$evidence.executable_path; creation_date = [string]$evidence.creation_date
        command_line_sha256 = [string]$evidence.command_line_sha256; identity_capture = 'verified'
        working_directory = [string]$svc.directory; port = [int]$svc.port
        started_at = ([datetime]$proc.CreationDate).ToString('o'); reconciled_at = (Get-Date).ToString('o')
        config_revision = [string]$Config.revision
    }
    if ($svc.PSObject.Properties.Name -contains 'module' -and $svc.module) { $record['module'] = [string]$svc.module }
    if ($svc.PSObject.Properties.Name -contains 'entrypoint' -and $svc.entrypoint) { $record['entrypoint'] = [string]$svc.entrypoint }
    $identityPath = Join-Path $StateDir "$Name.identity.json"
    $identityTemp = "$identityPath.$PID.tmp"
    $pidPath = Get-PidFile $Name
    $pidTemp = "$pidPath.$PID.tmp"
    try {
        [IO.File]::WriteAllText($identityTemp, ($record | ConvertTo-Json -Depth 6), [Text.UTF8Encoding]::new($false))
        [IO.File]::WriteAllText($pidTemp, [string]$listener, [Text.Encoding]::ASCII)
        Move-Item -LiteralPath $identityTemp -Destination $identityPath -Force
        Move-Item -LiteralPath $pidTemp -Destination $pidPath -Force
    } finally { Remove-Item -LiteralPath $identityTemp,$pidTemp -Force -ErrorAction SilentlyContinue }
    $verified = Test-ManagedIdentity -Name $Name -ListenerPid $listener
    if (-not $verified.ok) { throw "Identity reconciliation write did not verify for '$Name': $($verified.reason)." }
    Write-Host "[repair] reconciled verified $Name listener PID $listener on port $($svc.port); no service was restarted"
}

function Repair-Stack([string]$Scope) {
    if ($Scope -eq 'all') {
        foreach ($name in @(Get-ManagedServiceNames)) {
            $svc = $Config.$name
            $listener = Get-ListeningPid -Port ([int]$svc.port)
            $identity = Test-ManagedIdentity -Name $name -ListenerPid $listener
            if (-not $identity.ok) { Repair-ManagedServiceIdentity -Name $name }
        }
        return
    }
    Repair-ManagedServiceIdentity -Name $Scope
}
function Wait-Health([string]$Url, [int]$TimeoutSeconds, [string]$Label) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $probe = Test-HealthUrl -Url $Url
        if ($probe.ok) {
            Write-Host "[ready] $Label responded at $Url"
            return $probe
        }
        Start-Sleep -Seconds 2
    }
    return @{ ok = $false; status = $null; body = 'readiness timeout' }
}

# â”€â”€ Per-service environment â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

function Apply-ServiceEnvironment($Svc) {
    <#
        Apply one service's declared environment and return the previous values
        so the supervisor can restore itself. Without this, cloud's NIBLIT_PORT
        (or the paper account paths) would leak into whichever service started
        next and quietly change its behaviour.
    #>
    $previous = @{}
    if ($Svc.PSObject.Properties.Name -contains 'env') {
        foreach ($key in $Svc.env.PSObject.Properties.Name) {
            $value = [string]$Svc.env.$key
            # A *_FILE / *_DB setting owns its directory: create it, so a first
            # run fails on a real defect rather than a missing parent folder.
            if ($value -and $key -match '_(FILE|DB)$') {
                $parent = Split-Path -Parent $value
                if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
            }
            if (-not $previous.ContainsKey($key)) {
                $previous[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
            }
            [Environment]::SetEnvironmentVariable($key, $value, 'Process')
        }
    }
    if ($Svc.PSObject.Properties.Name -contains 'secrets') {
        foreach ($envName in $Svc.secrets.PSObject.Properties.Name) {
            if (-not $previous.ContainsKey($envName)) {
                $previous[$envName] = [Environment]::GetEnvironmentVariable($envName, 'Process')
            }
            $value = Get-ServiceSecret ([string]$Svc.secrets.$envName)
            if ($value) {
                [Environment]::SetEnvironmentVariable($envName, $value, 'Process')
                Write-Host "[start] $envName loaded from secrets directory"
            } else {
                Write-Host "[start] $envName not configured; the dependent API stays fail-closed"
            }
        }
    }
    return $previous
}

function Restore-Environment($Previous) {
    if (-not $Previous) { return }
    foreach ($key in $Previous.Keys) {
        [Environment]::SetEnvironmentVariable($key, $Previous[$key], 'Process')
    }
}

# â”€â”€ Managed service lifecycle â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

function Start-ManagedService([string]$Name) {
    $svc = $Config.$Name
    if (-not $svc) { throw "No configuration block for managed service '$Name'." }

    $existing = Get-ListeningPid -Port ([int]$svc.port)
    if ($existing) {
        throw "Port $($svc.port) is already served by PID $existing; refusing a duplicate $Name instance."
    }

    if ($svc.PSObject.Properties.Name -contains 'required_files') {
        foreach ($relative in @($svc.required_files)) {
            $path = Join-Path ([string]$svc.directory) ([string]$relative)
            if (-not (Test-Path -LiteralPath $path)) { throw "$Name prerequisite missing: $path" }
        }
    }

    $previous = Apply-ServiceEnvironment $svc
    try {
        if ($svc.PSObject.Properties.Name -contains 'required_env_files') {
            foreach ($envName in @($svc.required_env_files)) {
                $path = [Environment]::GetEnvironmentVariable([string]$envName, 'Process')
                if (-not $path -or -not (Test-Path -LiteralPath $path)) {
                    throw "$Name prerequisite $envName not found: '$path'"
                }
            }
        }

        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $stdout = Join-Path $LogDir "runtime-$Name-$stamp.log"
        $stderr = Join-Path $LogDir "runtime-$Name-$stamp.err.log"

        $identity = @{}
        if ($svc.PSObject.Properties.Name -contains 'module' -and $svc.module) {
            $launcher = [string]$svc.python
            $argv = @('-m', 'uvicorn', [string]$svc.module, '--host', [string]$svc.host, '--port', [string]$svc.port)
            $described = "$($svc.module) on $($svc.host):$($svc.port)"
            $identity['module'] = [string]$svc.module
        } elseif ($svc.PSObject.Properties.Name -contains 'entrypoint' -and $svc.entrypoint) {
            $scriptPath = Join-Path ([string]$svc.directory) ([string]$svc.entrypoint)
            if (-not (Test-Path -LiteralPath $scriptPath)) { throw "$Name entrypoint missing: $scriptPath" }
            $launcher = [string]$svc.python
            $argv = @([string]$svc.entrypoint)
            $described = "$($svc.entrypoint) in $($svc.directory) on port $($svc.port)"
            $identity['entrypoint'] = [string]$svc.entrypoint
        } else {
            throw "$Name declares neither 'module' nor 'entrypoint'; the descriptor is incomplete."
        }

        $proc = Start-Process -FilePath $launcher `
            -ArgumentList $argv `
            -WorkingDirectory ([string]$svc.directory) `
            -RedirectStandardOutput $stdout -RedirectStandardError $stderr `
            -WindowStyle Hidden -PassThru

        Set-Content -LiteralPath (Get-PidFile $Name) -Value $proc.Id -Encoding ascii
        $processEvidence = $null
        for ($attempt = 0; $attempt -lt 10 -and -not $processEvidence; $attempt++) {
            Start-Sleep -Milliseconds 100
            $processEvidence = Get-ProcessEvidence ([int]$proc.Id)
        }
        $record = @{
            identity_version = 2
            pid = $proc.Id
            executable = $launcher
            executable_path = if ($processEvidence) { $processEvidence.executable_path } else { '' }
            creation_date = if ($processEvidence) { $processEvidence.creation_date } else { '' }
            command_line_sha256 = if ($processEvidence) { $processEvidence.command_line_sha256 } else { '' }
            identity_capture = if ($processEvidence) { 'verified' } else { 'unavailable_at_start' }
            working_directory = [string]$svc.directory
            port = [int]$svc.port
            started_at = (Get-Date).ToString('o')
            config_revision = [string]$Config.revision
            stdout = $stdout
            stderr = $stderr
        }
        foreach ($key in $identity.Keys) { $record[$key] = $identity[$key] }
        $record | ConvertTo-Json -Depth 5 |
            Set-Content -LiteralPath (Join-Path $StateDir "$Name.identity.json") -Encoding utf8
        Write-Host "[start] $Name PID $($proc.Id) -> $described"
    } finally {
        Restore-Environment $previous
    }
}

function Stop-ProcessTree([string]$Name) {
    $svc = $Config.$Name
    if (-not $svc) { throw "No configuration block for managed service '$Name'." }
    $processId = Get-RecordedPid $Name
    if (-not $processId -or -not (Test-ProcessAlive $processId)) {
        $listener = Get-ListeningPid -Port ([int]$svc.port)
        if ($listener) { throw "Refusing to stop '$Name': port $($svc.port) is served by unowned PID $listener; no process was changed." }
        Remove-Item -LiteralPath (Get-PidFile $Name) -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath (Join-Path $StateDir "$Name.identity.json") -ErrorAction SilentlyContinue
        Write-Host "[stop] $Name is not running; stale state records cleared"
        return
    }
    $listener = Get-ListeningPid -Port ([int]$svc.port)
    $identity = Test-ManagedIdentity -Name $Name -ListenerPid $listener
    if (-not $identity.ok) { throw "Refusing to stop '$Name': process identity is not verified ($($identity.reason)); no process was changed." }
    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$processId" -ErrorAction SilentlyContinue)
    foreach ($child in $children) {
        $grand = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$($child.ProcessId)" -ErrorAction SilentlyContinue)
        foreach ($g in $grand) { Stop-Process -Id $g.ProcessId -Force -ErrorAction SilentlyContinue }
        Stop-Process -Id $child.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
    Write-Host "[stop] $Name (verified PID $processId) terminated"
    Remove-Item -LiteralPath (Get-PidFile $Name) -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $StateDir "$Name.identity.json") -ErrorAction SilentlyContinue
}
function Start-Stack([string]$Scope) {
    if ($Scope -eq 'all') {
        foreach ($name in @(Get-ManagedServiceNames)) {
            Start-ManagedService $name
            $svc = $Config.$name
            $probe = Wait-Health -Url $svc.health_url -TimeoutSeconds ([int]$svc.ready_timeout_seconds) -Label $name
            if (-not $probe.ok) { throw "$name did not become ready; inspect $LogDir" }
        }
        return
    }
    foreach ($needed in @(Get-DependencyAncestors $Scope)) {
        $neededDependency = @($Config.dependencies | Where-Object { $_.name -eq [string]$needed })[0]
        $neededProbe = Test-HealthUrl -Url ([string]$neededDependency.url) -TimeoutSeconds 5
        if (-not $neededProbe.ok) {
            throw "Cannot start '$Scope': prerequisite '$needed' is not ready at $($neededDependency.url). Start the dependency graph in order."
        }
    }
    Start-ManagedService $Scope
    $svc = $Config.$Scope
    $probe = Wait-Health -Url $svc.health_url -TimeoutSeconds ([int]$svc.ready_timeout_seconds) -Label $Scope
    if (-not $probe.ok) { throw "$Scope did not become ready; inspect $LogDir" }
}

function Stop-Stack([string]$Scope) {
    if ($Scope -eq 'all') {
        # Reverse dependency order: dependants stop before what they depend on.
        $names = @(Get-ManagedServiceNames)
        for ($i = $names.Count - 1; $i -ge 0; $i--) {
            Stop-ProcessTree $names[$i]
        }
        return
    }
    $dependents = @(Get-DependentServices $Scope)
    $activeDependents = @()
    foreach ($dependentName in $dependents) {
        $dependent = @($Config.dependencies | Where-Object { $_.name -eq $dependentName })[0]
        if (-not $dependent) { continue }
        $probe = Test-HealthUrl -Url ([string]$dependent.url) -TimeoutSeconds 3
        if ($probe.ok) { $activeDependents += $dependentName }
    }
    if ($activeDependents.Count -gt 0) {
        throw "Cannot stop '$Scope' while dependent service(s) are ready: $($activeDependents -join ', '). Stop dependants first or use 'stop all'."
    }
    Stop-ProcessTree $Scope
}

# â”€â”€ Reporting â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

function Show-Status {
    $rows = @()
    foreach ($name in @(Get-ManagedServiceNames)) {
        $svc = $Config.$name
        $recorded = Get-RecordedPid $name
        $listener = Get-ListeningPid -Port ([int]$svc.port)
        $probe = Test-HealthUrl -Url $svc.health_url
        $identityCheck = Test-ManagedIdentity -Name $name -ListenerPid $listener
        $rows += [pscustomobject]@{
            service = $name
            recorded_pid = $recorded
            listener_pid = $listener
            identity = $(if ($identityCheck.ok) { 'verified' } else { 'MISMATCH' })
            identity_reason = $identityCheck.reason
            port = $svc.port
            health = $(if ($probe.ok) { 'healthy' } else { 'unavailable' })
            health_url = $svc.health_url
            revision = $Config.revision
        }
    }
    $rows | Format-Table -AutoSize | Out-String -Width 220 | Write-Host
}

function Get-DoctorReport {
    $order = @(Get-DependencyOrder)
    $states = @{}
    $failures = @()
    $rows = @()
    foreach ($name in $order) {
        $dep = @($Config.dependencies | Where-Object { $_.name -eq $name })[0]
        $probe = Test-HealthUrl -Url $dep.url -TimeoutSeconds 5
        $ready = [bool]$probe.ok
        $blockedBy = @()
        foreach ($needed in @($dep.depends_on)) {
            if (-not $needed) { continue }
            if (-not ($states.ContainsKey($needed) -and $states[$needed].ready)) { $blockedBy += [string]$needed }
        }
        $state = 'unavailable'
        if ($ready) { $state = 'ready' } elseif ($blockedBy.Count -gt 0) { $state = 'blocked' } elseif ($dep.required) { $state = 'failed' } else { $state = 'optional-unavailable' }
        if ($dep.required -and -not $ready) { $failures += "$name($state)" }
        $states[$name] = @{ ready = $ready; required = [bool]$dep.required }
        $rows += [pscustomobject]@{ order=$rows.Count; dependency=[string]$name; kind=[string]$dep.kind; required=[bool]$dep.required; state=$state; http=$probe.status; blocked_by=@($blockedBy) }
    }
    $managed = @()
    foreach ($name in @(Get-ManagedServiceNames)) {
        $svc = $Config.$name
        $dependency = @($Config.dependencies | Where-Object { $_.name -eq $name })[0]
        $required = [bool]$dependency.required
        $listener = Get-ListeningPid -Port ([int]$svc.port)
        $identity = Test-ManagedIdentity -Name $name -ListenerPid $listener
        $probe = Test-HealthUrl -Url $svc.health_url -TimeoutSeconds 5
        $managed += [pscustomobject]@{ service=$name; required=$required; recorded_pid=$identity.recorded; listener_pid=$identity.listener; identity_ok=[bool]$identity.ok; identity_reason=[string]$identity.reason; port=[int]$svc.port; health=[bool]$probe.ok; health_url=[string]$svc.health_url }
        if ($required -and -not $identity.ok) { $failures += "$name(identity:$($identity.reason))" }
        if ($required -and -not $probe.ok) { $failures += "$name(health:unavailable)" }
    }
    return [pscustomobject]@{ schema='niblit.runtime-doctor/1'; config_revision=[string]$Config.revision; status=$(if($failures.Count -eq 0){'ready'}else{'not_ready'}); dependency_order=@($order); dependencies=@($rows); managed_services=@($managed); failures=@($failures|Select-Object -Unique); observed_at=(Get-Date).ToString('o') }
}

function Show-Doctor {
    $report = Get-DoctorReport
    if ($JsonOutput) {
        $report | ConvertTo-Json -Depth 10 -Compress | Write-Output
        if ($report.status -ne 'ready') { exit 1 }
        return
    }
    Write-Host "Niblit dependency doctor (config revision $($report.config_revision))"
    Write-Host ("dependency order: " + ($report.dependency_order -join ' -> '))
    $report.dependencies | Select-Object order,dependency,kind,required,state,http | Format-Table -AutoSize | Out-String -Width 300 | Write-Host
    foreach ($item in $report.managed_services) { Write-Host ("[supervised] {0}: recorded={1} listener={2} {3} ({4})" -f $item.service,$item.recorded_pid,$item.listener_pid,$(if($item.identity_ok){'verified'}else{'MISMATCH'}),$item.identity_reason) }
    if ($report.failures.Count -gt 0) { Write-Host ("[doctor] NOT READY: " + ($report.failures -join ', ')); exit 1 }
    Write-Host '[doctor] dependency graph valid, required services ready, managed identities match'
}
function Show-Health {
    foreach ($name in @(Get-ManagedServiceNames)) {
        $svc = $Config.$name
        $probe = Test-HealthUrl -Url $svc.health_url
        Write-Host ("[{0}] {1} -> HTTP {2}" -f $name, $svc.health_url, $probe.status)
        if ($probe.body) {
            $text = [string]$probe.body
            if ($text.Length -gt 600) { $text = $text.Substring(0, 600) + '...' }
            Write-Host $text
        }
    }
}

function Show-Diagnostics {
    Write-Host "Config: $ConfigPath (revision $($Config.revision))"
    Write-Host "State : $StateDir"
    Write-Host "Logs  : $LogDir"
    Write-Host ("Dependency order: " + ((Get-DependencyOrder) -join ' -> '))

    $binary = ''
    if ($Config.PSObject.Properties.Name -contains 'cloud' -and $Config.cloud.env) {
        $binary = [string]$Config.cloud.env.NIBLIT_LLAMA_SERVER_BIN
    }
    if ($binary) {
        Write-Host "llama.cpp binary: $binary (exists: $(Test-Path -LiteralPath $binary))"
        if (Test-Path -LiteralPath $binary) {
            $version = & $binary --version 2>&1 | Select-Object -First 3
            Write-Host ($version -join ' ')
        }
    }
    if ($Config.PSObject.Properties.Name -contains 'cloud' -and $Config.cloud.env) {
        $modelDir = [string]$Config.cloud.env.NIBLIT_GGUF_MODEL_DIR
        Write-Host "Model directory: $modelDir"
        if ($modelDir -and (Test-Path -LiteralPath $modelDir)) {
            Get-ChildItem -LiteralPath $modelDir -Filter *.gguf |
                Select-Object Name, @{n = 'GiB'; e = { [math]::Round($_.Length / 1GB, 2) } } |
                Format-Table -AutoSize
        }
    }

    foreach ($name in @(Get-ManagedServiceNames)) {
        $idFile = Join-Path $StateDir "$name.identity.json"
        if (Test-Path -LiteralPath $idFile) {
            Write-Host "--- $name identity ---"
            Get-Content -LiteralPath $idFile -Raw
        }
        $latest = Get-ChildItem -LiteralPath $LogDir -Filter "runtime-$name-*.log" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($latest) {
            Write-Host "--- $name log tail ($($latest.Name)) ---"
            Get-Content -LiteralPath $latest.FullName -Tail 20
        }
    }
    Show-Status
}

# â”€â”€ Dispatch â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

try {
    switch ($Action) {
        'start' {
            Assert-Scope $Service
            Start-Stack $Service
            Show-Status
        }
        'stop' {
            Assert-Scope $Service
            Stop-Stack $Service
            Show-Status
        }
        'restart' {
            Assert-Scope $Service
            Stop-Stack $Service
            Start-Sleep -Seconds 2
            Start-Stack $Service
            Show-Status
        }
        'status' { Show-Status }
        'doctor' { Show-Doctor }
        'repair' { Assert-Scope $Service; Repair-Stack $Service; Show-Doctor }
        'validate' {
            $validatedOrder = @(Test-RuntimeDescriptor)
            Write-Host "[validate] descriptor $($Config.revision) is valid"
            Write-Host ("[validate] dependency order: " + ($validatedOrder -join ' -> '))
            Write-Host '[validate] managed service paths, loopback bindings, health contracts and unique ports verified'
        }
        'health' { Show-Health }
        'diagnostics' { Show-Diagnostics }
    }
} catch {
    Write-Host "[error] $($_.Exception.Message)"
    exit 1
}






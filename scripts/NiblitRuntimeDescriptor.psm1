<#
    The one PowerShell reader for a Niblit runtime descriptor.

    Scripts never carry their own ports or health routes. They ask this module,
    which reads config/runtime.r23.json (or NIBLIT_RUNTIME_CONFIG) and throws
    when a name is not declared. Modules/runtime_descriptor.py applies the same
    rules for Python consumers.

    A generated descriptor such as the VPS MCP runtime files uses the same
    schema, so -Path reads it with these same rules. Each path is cached once.
#>

Set-StrictMode -Version Latest

$script:Cache = @{}

function Get-NiblitDescriptorPath {
    <# The default descriptor path. NIBLIT_RUNTIME_CONFIG overrides the repository default. #>
    if ($env:NIBLIT_RUNTIME_CONFIG) { return $env:NIBLIT_RUNTIME_CONFIG }
    return (Join-Path (Split-Path -Parent $PSScriptRoot) 'config/runtime.r23.json')
}

function Get-NiblitDescriptor {
    <# Load and cache one descriptor file. Throws when the file is missing. #>
    param([string]$Path = '')

    $requested = if ($Path) { $Path } else { Get-NiblitDescriptorPath }
    if (-not (Test-Path -LiteralPath $requested -PathType Leaf)) {
        throw "Runtime descriptor not found: $requested"
    }
    $resolved = (Resolve-Path -LiteralPath $requested).Path
    if (-not $script:Cache.ContainsKey($resolved)) {
        $script:Cache[$resolved] = Get-Content -LiteralPath $resolved -Raw | ConvertFrom-Json
    }
    return $script:Cache[$resolved]
}

function Get-NiblitService {
    <# The declared contract for one service: kind, port, health route, block. #>
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string]$Path = ''
    )

    $cfg = Get-NiblitDescriptor -Path $Path
    $where = if ($Path) { $Path } else { Get-NiblitDescriptorPath }
    $matches = @($cfg.dependencies | Where-Object { $_.name -eq $Name })
    if ($matches.Count -ne 1) {
        throw "Service '$Name' is not declared exactly once in $where"
    }
    $contract = $matches[0]
    $uri = $null
    if (-not [Uri]::TryCreate([string]$contract.url, [UriKind]::Absolute, [ref]$uri)) {
        throw "Service '$Name' has no absolute health route in $where"
    }
    $block = $null
    if ($cfg.PSObject.Properties.Name -contains $Name) { $block = $cfg.$Name }
    [pscustomobject]@{
        name       = $Name
        kind       = [string]$contract.kind
        required   = [bool]$contract.required
        health_url = [string]$contract.url
        base_url   = $uri.GetLeftPart([UriPartial]::Authority)
        port       = [int]$uri.Port
        block      = $block
    }
}

function Get-NiblitServicePort {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string]$Path = ''
    )
    (Get-NiblitService -Name $Name -Path $Path).port
}

function Get-NiblitServiceHealthUrl {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string]$Path = ''
    )
    (Get-NiblitService -Name $Name -Path $Path).health_url
}

function Get-NiblitServiceBaseUrl {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string]$Path = ''
    )
    (Get-NiblitService -Name $Name -Path $Path).base_url
}

function Get-NiblitHostPrerequisites {
    <# Host-level prerequisites. They are not Niblit services and are never started here. #>
    param([string]$Path = '')

    $cfg = Get-NiblitDescriptor -Path $Path
    if (-not ($cfg.PSObject.Properties.Name -contains 'host_prerequisites')) { return @() }
    return @($cfg.host_prerequisites)
}

function Get-NiblitHostPrerequisite {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string]$Path = ''
    )

    $where = if ($Path) { $Path } else { Get-NiblitDescriptorPath }
    $matches = @(Get-NiblitHostPrerequisites -Path $Path | Where-Object { $_.name -eq $Name })
    if ($matches.Count -ne 1) {
        throw "Host prerequisite '$Name' is not declared in $where"
    }
    return $matches[0]
}

function Get-NiblitReservedPorts {
    param([string]$Path = '')

    $cfg = Get-NiblitDescriptor -Path $Path
    if (-not ($cfg.PSObject.Properties.Name -contains 'reserved_ports')) { return @() }
    return @($cfg.reserved_ports)
}

Export-ModuleMember -Function Get-NiblitDescriptorPath, Get-NiblitDescriptor, Get-NiblitService,
    Get-NiblitServicePort, Get-NiblitServiceHealthUrl, Get-NiblitServiceBaseUrl,
    Get-NiblitHostPrerequisites, Get-NiblitHostPrerequisite, Get-NiblitReservedPorts

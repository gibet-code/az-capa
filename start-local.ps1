[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]*$')]
    [string] $Profile,

    [Parameter(ValueFromRemainingArguments)]
    [string[]] $FunctionsArguments
)

$ErrorActionPreference = 'Stop'
$profilePath = Join-Path $PSScriptRoot "local.settings.$Profile.json"
$activeSettingsPath = Join-Path $PSScriptRoot 'local.settings.json'
$activatePath = Join-Path $PSScriptRoot '.venv\Scripts\Activate.ps1'

if (-not (Test-Path -LiteralPath $profilePath -PathType Leaf)) {
    throw "Local settings profile not found: $profilePath"
}
if (-not (Test-Path -LiteralPath $activatePath -PathType Leaf)) {
    throw "Python virtual environment not found: $activatePath"
}

$settings = Get-Content -LiteralPath $profilePath -Raw | ConvertFrom-Json
if ($settings.Values.AZ_CAPACITY_START_STANDALONE_AZURITE -eq 'true') {
    if ([string] $settings.Values.AZ_CAPACITY_LOCAL_DEVELOPMENT -notmatch '^(true|1|yes|on)$') {
        throw 'Standalone Azurite profiles require AZ_CAPACITY_LOCAL_DEVELOPMENT=true for application storage isolation.'
    }
    & (Join-Path $PSScriptRoot 'start-azurite.ps1') `
        -Context ([string] $settings.Values.AZ_CAPACITY_AZURITE_CONTEXT) `
        -AppConnectionString ([string] $settings.Values.AzureWebJobsStorage) `
        -DurableConnectionString ([string] $settings.Values.AzureDurableFunctionStorage)
}
$settings | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $activeSettingsPath -Encoding utf8
. $activatePath

Write-Host "Using local settings profile '$Profile'."
Push-Location $PSScriptRoot
try {
    & func start @FunctionsArguments
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}

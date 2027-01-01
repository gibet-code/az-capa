[CmdletBinding()]
param(
    [string] $OutputDirectory = (Join-Path $PSScriptRoot 'artifacts'),
    [ValidatePattern('^https://')]
    [string] $PackageIndexUrl,
    [string] $ReleaseVersion,
    [switch] $NoCache,
    [ValidateSet('Auto', 'WSL', 'DockerDesktop', 'Linux')]
    [string] $Engine = 'Auto'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
Add-Type -AssemblyName System.IO.Compression.FileSystem

if (-not $PackageIndexUrl) {
    $PackageIndexUrl = if ($env:PIP_INDEX_URL) {
        $env:PIP_INDEX_URL
    }
    else {
        'https://pypi.org/simple'
    }
}
if ($PackageIndexUrl -notmatch '^https://') {
    throw 'The Python package index URL must use HTTPS.'
}

function Invoke-NativeCommand {
    param(
        [Parameter(Mandatory)]
        [string] $FilePath,

        [Parameter(Mandatory)]
        [string[]] $ArgumentList
    )

    & $FilePath @ArgumentList
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}: $FilePath $($ArgumentList -join ' ')"
    }
}

function Get-NativeCommandResult {
    param(
        [Parameter(Mandatory)]
        [string] $FilePath,

        [Parameter(Mandatory)]
        [string[]] $ArgumentList
    )

    # Windows PowerShell turns native stderr into errors before we can inspect the exit code.
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    $output = @(& $FilePath @ArgumentList 2>&1)
    [pscustomobject]@{
        ExitCode = $LASTEXITCODE
        Output = ($output -join "`n").Trim()
    }
}

function Get-PackageIdentity {
    param(
        [string] $Git,
        [string[]] $GitArguments,
        [string] $RequestedVersion
    )

    $revision = if ($Git) {
        Get-NativeCommandResult $Git ($GitArguments + @('rev-parse', '--short=12', 'HEAD'))
    }
    if (-not $revision -or $revision.ExitCode -ne 0) {
        if ($RequestedVersion) {
            throw 'Cannot verify the requested release tag without a Git checkout.'
        }
        Write-Warning 'Git revision unavailable; building an unversioned development package.'
        return [pscustomobject]@{ Version = 'development'; ArtifactId = (Get-Date -Format 'yyyyMMddHHmmss') }
    }

    $tags = Get-NativeCommandResult $Git ($GitArguments + @('tag', '--points-at', 'HEAD'))
    if ($tags.ExitCode -ne 0) {
        throw "Cannot read Git tags on HEAD: $($tags.Output)"
    }
    $stableTags = @($tags.Output -split '\r?\n' | Where-Object {
        $_ -cmatch '^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'
    })
    if ($RequestedVersion -and $stableTags -cnotcontains $RequestedVersion) {
        throw "Release tag '$RequestedVersion' must be a stable version pointing to HEAD."
    }

    $version = "development+$($revision.Output)"
    if ($stableTags.Count -gt 0) {
        $status = Get-NativeCommandResult $Git ($GitArguments + @('status', '--porcelain', '--untracked-files=normal'))
        if ($status.ExitCode -ne 0) {
            throw "Cannot verify the release checkout is clean: $($status.Output)"
        }
        if ($status.Output) {
            throw 'Cannot build from a tagged checkout with uncommitted changes. Use a clean checkout for the release.'
        }
        if ($RequestedVersion) {
            $version = $RequestedVersion
        }
        elseif ($stableTags.Count -eq 1) {
            $version = $stableTags[0]
        }
        else {
            throw "Multiple stable tags point to HEAD ($($stableTags -join ', ')). Select one with -ReleaseVersion."
        }
    }
    return [pscustomobject]@{ Version = $version; ArtifactId = $revision.Output }
}

$docker = $null
$dockerArguments = @()
$wslDistribution = $null
$isWindowsHost = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
$isLinuxHost = -not $isWindowsHost -and [System.Runtime.InteropServices.RuntimeInformation]::IsOSPlatform(
    [System.Runtime.InteropServices.OSPlatform]::Linux
)

if ($isLinuxHost) {
    if ($Engine -notin @('Auto', 'Linux')) {
        throw "Engine '$Engine' is only available on Windows."
    }
    $dockerCommand = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $dockerCommand) {
        throw 'Docker CLI was not found. Install Docker Engine and Buildx on Linux.'
    }
    $docker = $dockerCommand.Source
    $version = Get-NativeCommandResult $docker @('version', '--format', '{{.Server.Os}}')
    if ($version.ExitCode -ne 0) {
        throw "Docker engine is unavailable: $($version.Output)"
    }
    if ($version.Output -ne 'linux') {
        throw "Docker must use Linux containers; the current engine reports '$($version.Output)'."
    }
}
elseif (-not $isWindowsHost) {
    throw 'Only Windows and Linux hosts are supported.'
}
elseif ($Engine -eq 'Linux') {
    throw "Engine 'Linux' is only available on Linux."
}

if ($isWindowsHost -and $Engine -ne 'DockerDesktop') {
    $wslCommand = Get-Command wsl.exe -ErrorAction SilentlyContinue
    if ($wslCommand) {
        $distributions = Get-NativeCommandResult $wslCommand.Source @('--list', '--quiet')
        if ($distributions.ExitCode -eq 0) {
            foreach ($line in ($distributions.Output -split "`n")) {
                $distribution = ("$line" -replace "`0", '').Trim()
                if (-not $distribution -or $distribution -like 'docker-desktop*') {
                    continue
                }

                # Pin the Linux CLI and socket so Desktop integration cannot be selected.
                $arguments = @(
                    '--distribution', $distribution, '--user', 'root', '--exec',
                    '/usr/bin/docker', '--host', 'unix:///var/run/docker.sock'
                )
                $version = Get-NativeCommandResult $wslCommand.Source ($arguments + @('version', '--format', '{{.Server.Os}}'))
                if ($version.ExitCode -ne 0 -or $version.Output -ne 'linux') {
                    Write-Warning "Standalone Docker is unavailable in WSL distribution '${distribution}': $($version.Output)"
                    continue
                }
                $buildxVersion = Get-NativeCommandResult $wslCommand.Source ($arguments + @('buildx', 'version'))
                if ($buildxVersion.ExitCode -ne 0) {
                    Write-Warning "Docker Buildx is unavailable in WSL distribution '${distribution}': $($buildxVersion.Output)"
                    continue
                }

                $docker = $wslCommand.Source
                $dockerArguments = $arguments
                $wslDistribution = $distribution
                break
            }
        }
        else {
            Write-Warning "Could not list WSL distributions: $($distributions.Output)"
        }
    }

    if (-not $docker) {
        if ($Engine -eq 'WSL') {
            throw 'No standalone WSL Linux Docker engine with Buildx is available. Start the Docker service in a WSL distribution and retry.'
        }
        Write-Host 'No usable standalone WSL Docker engine found; checking Docker Desktop.'
    }
}

if (-not $docker) {
    $dockerCommand = Get-Command docker.exe -ErrorAction SilentlyContinue
    if ($dockerCommand) {
        $docker = $dockerCommand.Source
    }
    else {
        $docker = Join-Path $env:ProgramFiles 'Docker\Docker\resources\bin\docker.exe'
    }
    if (-not (Test-Path -LiteralPath $docker -PathType Leaf)) {
        throw 'Docker Desktop CLI was not found. Install Docker Desktop or use a standalone WSL Docker engine with Buildx.'
    }

    $version = Get-NativeCommandResult $docker @('version', '--format', '{{.Server.Os}}')
    if ($version.ExitCode -ne 0) {
        throw "Docker Desktop engine is unavailable: $($version.Output)"
    }
    $dockerOs = $version.Output
    if ($dockerOs -ne 'linux') {
        throw "Docker must use Linux containers; the current engine reports '$dockerOs'."
    }
}

if ($wslDistribution) {
    Write-Host "Engine:   WSL ($wslDistribution)"
}
elseif ($isLinuxHost) {
    Write-Host 'Engine:   Linux Docker CLI'
}
else {
    Write-Host 'Engine:   Docker Desktop (Windows CLI)'
}

Invoke-NativeCommand $docker ($dockerArguments + @('buildx', 'version'))

$resolvedOutput = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
$temporaryOutput = Join-Path ([System.IO.Path]::GetTempPath()) ("az-capacity-package-{0}" -f [guid]::NewGuid())
$dockerfile = Join-Path $PSScriptRoot 'tools\function-package\Dockerfile'

try {
    $buildRoot = $PSScriptRoot
    $buildOutput = $temporaryOutput
    if ($wslDistribution) {
        $pathArguments = @('--distribution', $wslDistribution, '--user', 'root', '--exec', 'wslpath', '-a', '-u')
        $buildRoot = (Invoke-NativeCommand $docker ($pathArguments + @($PSScriptRoot))).Trim()
        $dockerfile = "$buildRoot/tools/function-package/Dockerfile"
        $gitArguments = @('--distribution', $wslDistribution, '--exec', 'git', '-C', $buildRoot)
        $packageIdentity = Get-PackageIdentity -Git $docker -GitArguments $gitArguments -RequestedVersion $ReleaseVersion
    }
    else {
        $git = Get-Command git -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        $gitPath = if ($git) { $git.Source }
        $packageIdentity = Get-PackageIdentity -Git $gitPath -GitArguments @('-C', $buildRoot) -RequestedVersion $ReleaseVersion
    }

    New-Item -ItemType Directory -Path $temporaryOutput -Force | Out-Null
    New-Item -ItemType Directory -Path $resolvedOutput -Force | Out-Null
    if ($wslDistribution) {
        $buildOutput = (Invoke-NativeCommand $docker ($pathArguments + @($temporaryOutput))).Trim()
    }

    $buildArguments = @(
        'buildx', 'build',
        '--file', $dockerfile,
        '--platform', 'linux/amd64',
        '--target', 'export',
        '--build-arg', "PIP_INDEX_URL=$PackageIndexUrl",
        '--build-arg', "APP_VERSION=$($packageIdentity.Version)",
        '--output', "type=local,dest=$buildOutput"
    )
    if ($wslDistribution) {
        $buildArguments += @('--builder', 'default')
    }
    if ($NoCache) {
        $buildArguments += '--no-cache'
    }
    $buildArguments += $buildRoot

    Invoke-NativeCommand $docker ($dockerArguments + $buildArguments)

    $temporaryPackage = Join-Path $temporaryOutput 'az-capacity-function.zip'
    if (-not (Test-Path -LiteralPath $temporaryPackage -PathType Leaf)) {
        throw "Container build did not produce $temporaryPackage"
    }

    $packagePath = Join-Path $resolvedOutput "az-capacity-$($packageIdentity.ArtifactId).zip"
    $checksumPath = "$packagePath.sha256"
    Move-Item -LiteralPath $temporaryPackage -Destination $packagePath -Force

    $entries = [System.IO.Compression.ZipFile]::OpenRead($packagePath)
    try {
        $entryNames = @($entries.Entries.FullName)
        $transport = $entries.GetEntry('web/js/shared/transport.js')
        $index = $entries.GetEntry('web/index.html')
        $versionEntry = $entries.GetEntry('web/version.js')
        if (-not $transport -or -not $index -or -not $versionEntry) {
            throw 'Deployment package is missing the production frontend entry points.'
        }
        $reader = [System.IO.StreamReader]::new($transport.Open())
        try {
            $transportText = $reader.ReadToEnd()
        }
        finally {
            $reader.Dispose()
        }
        $reader = [System.IO.StreamReader]::new($versionEntry.Open())
        try {
            $versionText = $reader.ReadToEnd().Trim()
        }
        finally {
            $reader.Dispose()
        }
        if ($versionText -cne "const APP_VERSION = `"$($packageIdentity.Version)`";") {
            throw 'Deployment package version does not match the requested build version.'
        }
        $reader = [System.IO.StreamReader]::new($index.Open())
        try {
            $indexText = $reader.ReadToEnd()
        }
        finally {
            $reader.Dispose()
        }
        if ($transportText -ne [System.IO.File]::ReadAllText((Join-Path $PSScriptRoot 'web\js\shared\transport.js')) -or
            $transportText.Contains('createDemoTransport') -or
            -not $indexText.Contains('<script src="js/shared/transport.js"></script>') -or
            $indexText.Contains('demo/bootstrap.js') -or $indexText.Contains('demo/fixtures.json')) {
            throw 'Deployment package does not select the production-only transport.'
        }
    }
    finally {
        $entries.Dispose()
    }

    $requiredEntries = @('host.json', 'function_app.py', 'requirements.txt')
    foreach ($requiredEntry in $requiredEntries) {
        if ($requiredEntry -notin $entryNames) {
            throw "Deployment package is missing required root entry '$requiredEntry'."
        }
    }
    if (-not ($entryNames | Where-Object { $_ -like '.python_packages/lib/site-packages/*' })) {
        throw 'Deployment package does not contain Python runtime dependencies.'
    }

    $forbiddenPatterns = @('tests/*', 'local.settings*.json', '.git/*', 'tools/*', 'infra/*', 'demo/*', 'web/demo/*')
    foreach ($pattern in $forbiddenPatterns) {
        if ($entryNames | Where-Object { $_ -like $pattern }) {
            throw "Deployment package contains forbidden content matching '$pattern'."
        }
    }

    $package = Get-Item -LiteralPath $packagePath
    if ($package.Length -ge 1GB) {
        throw 'Deployment package exceeds the Azure Functions 1 GB package limit.'
    }

    $hash = (Get-FileHash -LiteralPath $packagePath -Algorithm SHA256).Hash.ToLowerInvariant()
    "$hash  $($package.Name)" | Set-Content -LiteralPath $checksumPath -Encoding ascii

    Write-Host "Package:  $packagePath"
    Write-Host "Version:  $($packageIdentity.Version)"
    Write-Host ("Size:     {0:N2} MB" -f ($package.Length / 1MB))
    Write-Host "SHA-256:  $hash"
}
finally {
    Remove-Item -LiteralPath $temporaryOutput -Recurse -Force -ErrorAction SilentlyContinue
}